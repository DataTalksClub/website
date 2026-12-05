"""Synthetic tests for the guarded CMP history reconciliation.

Every source here is a synthetic SQLite database shaped like the CMP export
(the fixture lives in ``test_cmp_learner_history_import``).  No real export is
read and no personal data reaches this suite.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
import stat
import tempfile
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest import mock

from django.core import mail
from django.db import models, transaction
from django.db.models.signals import post_save, pre_save

from accounts.models import User
from courses.models import (
    Answer,
    CmpHistoryClaim,
    CmpHistoryImportBinding,
    CmpHistoryImportProgress,
    Cohort,
    Course,
    CourseRegistration,
    CriteriaResponse,
    Enrollment,
    PeerReview,
    ProjectEvaluationScore,
    ProjectSubmission,
    Question,
    Submission,
    UserWrappedStatistics,
)
from courses.services.cmp_history_reconciliation import (
    IDENTITY_FIELDS,
    MANIFEST_VERSION,
    TRUSTED_FIELDS,
    apply_reconciliation,
    plan_reconciliation,
    write_manifest,
)
from courses.services.cmp_learner_history_import import (
    BINDING_KIND,
    TABLE_ORDER,
    TABLE_PLANS,
    CmpHistoryClaims,
    CmpHistoryImportError,
    Resolution,
)
from courses.tests.test_cmp_learner_history_import import (
    MOMENT,
    MOMENT_UTC,
    SOURCE_SCHEMA,
    HistoryImportFixture,
    answer_row,
    criteria_response_row,
    enrollment_row,
    evaluation_score_row,
    peer_review_row,
    project_submission_row,
    registration_row,
    submission_row,
    user_wrapped_row,
)

PROJECT_ROOT = Path(__file__).resolve().parents[2]
SECRET = "SECRET-VALUE-42"
LATE_CERTIFICATE = "https://certificate.invalid/late"


def _columns() -> dict[str, list[str]]:
    connection = sqlite3.connect(":memory:")
    connection.executescript(SOURCE_SCHEMA)
    names = {
        table: [row[1] for row in connection.execute(f"pragma table_info({table})")]
        for table in TABLE_ORDER
    }
    connection.close()
    return names


COLUMNS = _columns()

# The registration table as the real export shapes it: every optional column
# the importer's builder knows how to read, next to the confirmation machinery
# it must never touch.
EXTENDED_SOURCE_SCHEMA = SOURCE_SCHEMA.replace(
    "course_id INTEGER, user_id INTEGER, campaign_id INTEGER, company_name TEXT\n);",
    "course_id INTEGER, user_id INTEGER, campaign_id INTEGER, company_name TEXT,\n"
    "    status TEXT, source TEXT, email_confirmed INTEGER, email_confirmation_token TEXT,\n"
    "    email_confirmation_confirmed_at TEXT, email_confirmation_sent_at INTEGER,\n"
    "    ukraine_region TEXT, years_experience TEXT, experience TEXT, linkedin_url TEXT,\n"
    "    github_url TEXT, prereq_python INTEGER, prereq_docker INTEGER, prereq_cli INTEGER,\n"
    "    prereq_http INTEGER, why_join TEXT, accepted_nebius_sharing INTEGER, "
    "auto_approved_at TEXT\n"
    ");",
)

CONTENT: dict[str, list[tuple]] = {
    "courses_course": [(1, "de-zoomcamp-2025")],
    "courses_registrationcampaign": [(1, "de-zoomcamp", 1)],
    "courses_homework": [(1, 1, "module-1")],
    "courses_question": [(1, 1, "How many rows?")],
    "courses_project": [(1, 1, "capstone")],
    "courses_reviewcriteria": [(1, 1, "Is the problem described?")],
    "courses_wrappedstatistics": [(1, 2025, 0, 0, 0, 0.0, 0, 0, "[]", "[]", None, None)],
}

# One row per table in which every column the importer's builder assigns holds
# a value the model's own default could not produce.
DISTINCTIVE: dict[str, tuple] = {
    "courses_courseregistration": (
        1,
        "learner1@example.invalid",
        "learner1@example.invalid",
        "Learner 1",
        "NL",
        "Europe",
        "data_engineer",
        "A comment",
        1,
        MOMENT,
        MOMENT,
        1,
        1,
        1,
        "Acme",
        "approved",
        "xsell",
        1,
        "SECRET-CMP-TOKEN",
        MOMENT,
        2,
        "Kyiv",
        "lt1",
        "Ten years",
        "https://linkedin.invalid/x",
        "https://github.invalid/x",
        1,
        1,
        1,
        1,
        "Because",
        1,
        MOMENT,
    ),
    "courses_enrollment": (
        1,
        MOMENT,
        "Pseudonym 1",
        0,
        "Cert Name",
        7,
        1,
        1,
        5,
        "https://certificate.invalid/x",
        1,
        1,
    ),
    "courses_submission": (
        1,
        "https://homework.invalid/repo",
        '["https://post.invalid/one"]',
        3.5,
        2.0,
        "Problems",
        "An FAQ",
        MOMENT,
        6,
        1,
        2,
        9,
        1,
        1,
        1,
        "https://faq.invalid/x",
    ),
    "courses_answer": (1, "answer", 1, 1, 1),
    "courses_projectsubmission": (
        1,
        "https://github.invalid/project",
        "abc1234",
        "[]",
        "An FAQ",
        4.0,
        "Problems",
        MOMENT,
        1,
        1,
        1,
        1,
        1,
        1,
        2,
        12,
        20,
        1,
        25,
        "https://faq.invalid/x",
        1,
    ),
    "courses_peerreview": (1, "A note to the peer.", "[]", 1.5, "Problems", 1, 2, 1, "SU", MOMENT),
    "courses_criteriaresponse": (1, 1, 1, "2"),
    "courses_projectevaluationscore": (1, 3, 1, 1),
    "courses_userwrappedstatistics": (
        1,
        42,
        11.5,
        3,
        1,
        2,
        4,
        1,
        1,
        '[{"slug": "de-zoomcamp-2025"}]',
        7,
        "Pseudonym 1",
        MOMENT,
        1,
        1,
    ),
}

TWO_REGISTRATIONS = [registration_row(1), registration_row(2)]

# What ``edited_history`` changes in each table, and what the target must hold
# after an apply: one edited row for every table the history importer owns.
FINAL_EDITS: dict[str, dict[str, Any]] = {
    "courses_courseregistration": {"company_name": "Acme"},
    "courses_enrollment": {"certificate_url": LATE_CERTIFICATE},
    "courses_submission": {"time_spent_lectures": 4.5},
    "courses_answer": {"answer_text": "changed"},
    "courses_projectsubmission": {"time_spent": 9.0},
    "courses_peerreview": {"note_to_peer": "Edited note."},
    "courses_criteriaresponse": {"answer": "1"},
    "courses_projectevaluationscore": {"score": 5},
    "courses_userwrappedstatistics": {"total_points": 43},
}
FINAL_TARGETS: dict[type[models.Model], tuple[str, Any]] = {
    CourseRegistration: ("company_name", "Acme"),
    Enrollment: ("certificate_url", LATE_CERTIFICATE),
    Submission: ("time_spent_lectures", 4.5),
    Answer: ("answer_text", "changed"),
    ProjectSubmission: ("time_spent", 9.0),
    PeerReview: ("note_to_peer", "Edited note."),
    CriteriaResponse: ("answer", "1"),
    ProjectEvaluationScore: ("score", 5),
    UserWrappedStatistics: ("total_points", 43),
}


def edit(table: str, row: tuple, **changes: Any) -> tuple:
    """A source row with some columns replaced, by column name."""

    values = list(row)
    for name, value in changes.items():
        values[COLUMNS[table].index(name)] = value
    return tuple(values)


def history(**overrides: list[tuple]) -> dict[str, list[tuple]]:
    """One learner's history through the tables a single learner can fill."""

    tables: dict[str, list[tuple]] = {
        "courses_courseregistration": [registration_row(1)],
        "courses_enrollment": [enrollment_row(1)],
        "courses_submission": [submission_row(1)],
        "courses_answer": [answer_row(1)],
        "courses_projectsubmission": [project_submission_row(1)],
    }
    tables.update(overrides)
    return tables


def full_history() -> dict[str, list[tuple]]:
    """Two learners, so a peer review and its rubric answers exist too."""

    return {
        "courses_courseregistration": [registration_row(1), registration_row(2, user_id=2)],
        "courses_enrollment": [enrollment_row(1), enrollment_row(2, student_id=2)],
        "courses_submission": [
            submission_row(1),
            submission_row(2, student_id=2, enrollment_id=2),
        ],
        "courses_answer": [answer_row(1)],
        "courses_projectsubmission": [
            project_submission_row(1),
            project_submission_row(2, enrollment_id=2, student_id=2),
        ],
        "courses_peerreview": [peer_review_row(1)],
        "courses_criteriaresponse": [criteria_response_row(1)],
        "courses_projectevaluationscore": [evaluation_score_row(1)],
        "courses_userwrappedstatistics": [user_wrapped_row(1)],
    }


def edited_history() -> dict[str, list[tuple]]:
    """``full_history()`` with the first row of every table edited."""

    tables = full_history()
    for table, changes in FINAL_EDITS.items():
        tables[table][0] = edit(table, tables[table][0], **changes)
    return tables


def both_renamed() -> list[tuple]:
    return [
        edit("courses_courseregistration", row, company_name=f"Acme {row[0]}")
        for row in TWO_REGISTRATIONS
    ]


def stateful_registration(status: str, *, token: str, confirmed: int) -> tuple:
    """A registration row in ``EXTENDED_SOURCE_SCHEMA``'s column order."""

    return (
        1,
        "learner1@example.invalid",
        "learner1@example.invalid",
        "Learner 1",
        "NL",
        "Europe",
        "data_engineer",
        "",
        1,
        MOMENT,
        MOMENT,
        1,
        1,
        1,
        "",
        status,
        "",
        confirmed,
        token,
        None,
        0,
        "",
        "",
        "",
        "",
        "",
        0,
        0,
        0,
        0,
        "",
        0,
        None,
    )


def bookkeeping() -> tuple[list[tuple], ...]:
    """Everything an apply must leave exactly as it found it."""

    return (
        sorted(CmpHistoryClaim.objects.values_list("table", "source_id", "target_id")),
        sorted(
            CmpHistoryImportProgress.objects.values_list(
                "table", "last_source_id", "rows_created", "completed"
            )
        ),
        sorted(
            CmpHistoryImportBinding.objects.values_list(
                "kind", "source_sha256", "schema_version", "target_uuid"
            )
        ),
    )


class ReconciliationFixture(HistoryImportFixture):
    """A target, the snapshots it was loaded from, and the plan/apply calls."""

    baseline: Path

    def setUp(self) -> None:
        super().setUp()
        scratch = PROJECT_ROOT / ".tmp"
        scratch.mkdir(parents=True, exist_ok=True)
        self.root = Path(tempfile.mkdtemp(prefix="cmp-history-reconciliation-", dir=scratch))
        self.addCleanup(shutil.rmtree, self.root, True)

    def ensure_history(self) -> None:
        """Nothing to load for a fixture that loads its own rows."""

    def load(self, **tables: list[tuple]) -> Path:
        """Import a first snapshot and keep it as the baseline to diff against."""

        self.baseline = self.source(**tables)
        self.run_import(self.baseline)
        return self.baseline

    def custom_source(self, name: str, schema: str, **tables: list[tuple]) -> Path:
        path = self.root / name
        connection = sqlite3.connect(path)
        connection.executescript(schema)
        for table, rows in tables.items():
            if rows:
                placeholders = ",".join("?" * len(rows[0]))
                connection.executemany(f"insert into {table} values ({placeholders})", rows)
        connection.commit()
        connection.close()
        return path

    def plan(self, new: Path, old: Path | None = None, **overrides: Any):
        self.ensure_history()
        return plan_reconciliation(
            old or self.baseline, new, user_claims=self.user_claims, **overrides
        )

    def manifest(self, new: Path, old: Path | None = None, **overrides: Any) -> Path:
        report, salt = self.plan(new, old, **overrides)
        path = self.root / f"manifest-{len(list(self.root.iterdir()))}.json"
        write_manifest(report, salt, path)
        return path

    def apply(self, path: Path, new: Path, old: Path | None = None, **overrides: Any):
        self.ensure_history()
        return apply_reconciliation(
            old or self.baseline, new, path, user_claims=self.user_claims, **overrides
        )

    def table(self, report: Any, name: str) -> dict[str, Any]:
        return next(item for item in report.summary()["tables"] if item["table"] == name)

    def target(self, model: Any, source_id: int = 1) -> Any:
        """The target row a source id is claimed onto."""

        return model.objects.get(pk=self.claims(model._meta.db_table)[source_id])

    def two_learners(self) -> None:
        other = User.objects.create_user(username="learner-two", email="two@example.invalid")
        self.user_claims = {1: self.learner.pk, 2: other.pk}

    def load_two_registrations(self) -> Path:
        """Two claimed registrations; the final snapshot renames both."""

        self.load(**history(courses_courseregistration=TWO_REGISTRATIONS))
        return self.source(**history(courses_courseregistration=both_renamed()))


class LoadedHistory(ReconciliationFixture):
    """The standard single-learner history, imported on first use so a test
    that loads its own rows starts from an empty target."""

    def ensure_history(self) -> None:
        if getattr(self, "baseline", None) is None:
            self.load(**history())

    def final(self, **overrides: list[tuple]) -> Path:
        self.ensure_history()
        return self.source(**history(**overrides))

    def changed(self, text: str = SECRET) -> Path:
        return self.final(courses_answer=[edit("courses_answer", answer_row(1), answer_text=text)])

    def assert_refused(self, code: str, path: Path, new: Path, old: Path | None = None) -> None:
        with self.assertRaises(CmpHistoryImportError) as refusal:
            self.apply(path, new, old)
        self.assertEqual(str(refusal.exception), code)
        self.assertEqual(Answer.objects.get().answer_text, "answer 1")


class TrustedColumnTests(ReconciliationFixture):
    def test_only_trusted_and_identity_columns_are_ever_assigned_by_the_importer(
        self,
    ) -> None:
        """Both directions.  A column the builder assigns is either trusted or
        identity, and every trusted or identity column is one it assigns -- so a
        new importer mapping cannot become writable without being named here,
        and a name here cannot describe a column the importer never writes."""

        self.assertNotEqual(EXTENDED_SOURCE_SCHEMA, SOURCE_SCHEMA)
        path = self.custom_source(
            "distinctive.db",
            EXTENDED_SOURCE_SCHEMA,
            **CONTENT,
            **{table: [row] for table, row in DISTINCTIVE.items()},
        )
        claims = CmpHistoryClaims()
        claims.table("courses_enrollment")[1] = 1
        claims.table("courses_submission")[1] = 1
        claims.table("courses_projectsubmission").update({1: 1, 2: 2})
        claims.table("courses_peerreview")[1] = 1
        resolution = Resolution(
            users={1: 1},
            cohorts={1: 1},
            campaigns={1: 1},
            homework={1: 1},
            questions={1: 1},
            projects={1: 1},
            criteria={1: 1},
            wrapped={1: 1},
            claims=claims,
        )
        connection = sqlite3.connect(path)
        try:
            for plan in TABLE_PLANS:
                names = [row[1] for row in connection.execute(f"pragma table_info({plan.table})")]
                row = dict(zip(names, DISTINCTIVE[plan.table], strict=True))
                instance = plan.build(row, resolution)
                pristine = plan.model()
                assigned = {
                    field.attname
                    for field in plan.model._meta.concrete_fields
                    if getattr(instance, field.attname) != getattr(pristine, field.attname)
                }
                with self.subTest(table=plan.table):
                    self.assertEqual(
                        assigned,
                        set(TRUSTED_FIELDS[plan.table]) | set(IDENTITY_FIELDS[plan.table]),
                    )
        finally:
            connection.close()

    def test_the_site_s_own_columns_are_never_trusted(self) -> None:
        self.assertEqual(set(TRUSTED_FIELDS), set(TABLE_ORDER))
        self.assertEqual(set(IDENTITY_FIELDS), set(TABLE_ORDER))
        for table in TABLE_ORDER:
            trusted, identity = set(TRUSTED_FIELDS[table]), set(IDENTITY_FIELDS[table])
            self.assertFalse(trusted & identity)
            self.assertNotIn("id", trusted)
        self.assertNotIn("email_confirmation_token", TRUSTED_FIELDS["courses_courseregistration"])
        self.assertNotIn("referred_by", TRUSTED_FIELDS["courses_courseregistration"])
        self.assertNotIn("description", TRUSTED_FIELDS["courses_projectsubmission"])
        self.assertNotIn("criteria_scores", TRUSTED_FIELDS["courses_peerreview"])


class PlanTests(LoadedHistory):
    def test_every_history_table_is_compared_by_default(self) -> None:
        self.ensure_history()
        report, _salt = self.plan(self.baseline)
        self.assertEqual([item.table for item in report.tables], list(TABLE_ORDER))
        report, _salt = self.plan(self.changed(), tables=["courses_answer"])
        self.assertEqual([item.table for item in report.tables], ["courses_answer"])

    def test_a_changed_field_is_a_safe_update_while_the_target_holds_the_old_value(
        self,
    ) -> None:
        report, _salt = self.plan(self.changed())
        table = self.table(report, "courses_answer")
        self.assertEqual(table["row_outcomes"], {"safe_update": 1})
        self.assertEqual(table["field_outcomes"], {"answer_text": {"safe_update": 1}})
        self.assertTrue(report.summary()["ready"])
        # Planning wrote nothing.
        self.assertEqual(self.target(Answer).answer_text, "answer 1")

    def test_a_native_edit_is_a_conflict_and_the_plan_writes_nothing(self) -> None:
        self.ensure_history()
        Answer.objects.update(answer_text="native edit")
        report, _salt = self.plan(self.changed())
        table = self.table(report, "courses_answer")
        self.assertEqual(table["row_outcomes"], {"conflict": 1})
        self.assertEqual(table["field_outcomes"]["answer_text"], {"conflict": 1})
        self.assertFalse(report.summary()["ready"])
        self.assertEqual(Answer.objects.get().answer_text, "native edit")

    def test_already_applied_and_unchanged(self) -> None:
        self.ensure_history()
        Answer.objects.update(answer_text=SECRET)
        table = self.table(self.plan(self.changed())[0], "courses_answer")
        self.assertEqual(table["row_outcomes"], {"already_applied": 1})
        same = self.table(self.plan(self.baseline)[0], "courses_answer")
        self.assertEqual((same["unchanged"], same["changed_rows"]), (1, 0))

    def test_a_source_delete_is_reported_and_never_applied(self) -> None:
        final = self.final(courses_answer=[])
        table = self.table(self.plan(final)[0], "courses_answer")
        self.assertEqual(table["source_deleted"], 1)

        before = bookkeeping()
        result = self.apply(self.manifest(final), final).summary()

        self.assertEqual(result["applied_rows_total"], 0)
        self.assertEqual(Answer.objects.count(), 1)
        self.assertEqual(bookkeeping(), before)

    def test_a_missing_target_blocks_readiness(self) -> None:
        self.ensure_history()
        Answer.objects.all().delete()
        report, _salt = self.plan(self.changed())
        self.assertEqual(self.table(report, "courses_answer")["target_missing"], 1)
        self.assertFalse(report.summary()["ready"])

    def test_rows_new_in_the_final_snapshot_are_left_to_the_normal_importer(self) -> None:
        final = self.final(courses_answer=[answer_row(1), answer_row(2, question_id=2)])
        report, _salt = self.plan(final)
        table = self.table(report, "courses_answer")
        self.assertEqual((table["unclaimed_in_new"], table["row_outcomes"]), (1, {}))

    def test_changed_fields_are_named_by_table_and_nothing_is_written(self) -> None:
        final = self.final(
            courses_submission=[
                edit(
                    "courses_submission",
                    submission_row(1),
                    learning_in_public_links='["https://post.invalid/two"]',
                    time_spent_lectures=9.0,
                )
            ],
            courses_courseregistration=[
                edit("courses_courseregistration", registration_row(1), company_name="Renamed")
            ],
        )
        report, _salt = self.plan(final)
        self.assertEqual(
            set(self.table(report, "courses_submission")["field_outcomes"]),
            {"learning_in_public_links", "time_spent_lectures"},
        )
        self.assertEqual(
            self.table(report, "courses_courseregistration")["row_outcomes"], {"safe_update": 1}
        )
        self.assertEqual(self.target(Submission).time_spent_lectures, 3.5)
        self.assertEqual(self.target(CourseRegistration).company_name, "")

    def test_a_parent_or_natural_key_change_is_reported_and_never_applied(self) -> None:
        second = Question.objects.create(
            homework=self.homework, text="Second?", question_type="MC", answer_type="INT"
        )
        final = self.source(
            courses_question=[(1, 1, "How many rows?"), (2, 1, "Second?")],
            **history(
                courses_answer=[edit("courses_answer", answer_row(1), question_id=2)],
                courses_courseregistration=[
                    edit("courses_courseregistration", registration_row(1), email="moved@x.invalid")
                ],
            ),
        )
        report, _salt = self.plan(final)
        answers = next(item for item in report.tables if item.table == "courses_answer")
        self.assertEqual(answers.row_outcomes, {"identity_changed": 1})
        self.assertEqual(set(answers.entries[0].fields), {"question_id"})
        self.assertEqual(
            self.table(report, "courses_courseregistration")["row_outcomes"],
            {"identity_changed": 1},
        )
        self.assertFalse(report.summary()["ready"])

        self.apply(self.manifest(final), final).summary()

        answer = self.target(Answer)
        self.assertEqual((answer.question_id, answer.answer_text), (self.question.pk, "answer 1"))
        self.assertEqual(self.target(CourseRegistration).email, "learner1@example.invalid")
        self.assertEqual(CourseRegistration.objects.count(), 1)
        self.assertIsNotNone(second.pk)

    def test_confirmation_secrets_are_never_compared_or_written(self) -> None:
        """``status`` and ``email_confirmed`` are CMP facts the importer maps;
        the token and its send bookkeeping are the site's own and stay so."""

        self.baseline = self.custom_source(
            "state-baseline.db",
            EXTENDED_SOURCE_SCHEMA,
            courses_courseregistration=[
                stateful_registration("pending", token="SECRET-CMP-TOKEN-OLD", confirmed=0)
            ],
            **CONTENT,
        )
        self.run_import(self.baseline)
        CourseRegistration.objects.update(
            email_confirmation_token="SECRET-NATIVE-TOKEN-42", email_confirmation_resend_count=3
        )
        final = self.custom_source(
            "state-final.db",
            EXTENDED_SOURCE_SCHEMA,
            courses_courseregistration=[
                stateful_registration(
                    # The full width of ``status`` (16): PostgreSQL refuses a longer
                    # value where SQLite silently stores it.
                    "STATE-SECRET-NEW",
                    token="SECRET-CMP-TOKEN-NEW",
                    confirmed=1,
                )
            ],
            **CONTENT,
        )

        report, salt = self.plan(final)
        registrations = next(
            item for item in report.tables if item.table == "courses_courseregistration"
        )
        self.assertEqual(
            registrations.field_outcomes,
            {"status": {"safe_update": 1}, "email_confirmed": {"safe_update": 1}},
        )
        path = self.root / "manifest.json"
        write_manifest(report, salt, path)
        for text in (path.read_text(), json.dumps(report.summary())):
            self.assertNotIn("SECRET", text)
        result = self.apply(path, final).summary()

        registration = CourseRegistration.objects.get()
        self.assertEqual(
            (registration.status, registration.email_confirmed),
            ("STATE-SECRET-NEW", True),
        )
        self.assertEqual(registration.email_confirmation_token, "SECRET-NATIVE-TOKEN-42")
        self.assertEqual(registration.email_confirmation_resend_count, 3)
        self.assertNotIn("STATE-SECRET", json.dumps(result))

    def test_a_row_with_no_baseline_is_never_a_safe_update(self) -> None:
        older = self.source(**history(courses_answer=[]))  # from before the answer existed
        final = self.changed()
        table = self.table(self.plan(final, old=older)[0], "courses_answer")
        self.assertEqual((table["no_baseline"], table["row_outcomes"]), (1, {"conflict": 1}))

        self.apply(self.manifest(final, old=older), final, old=older).summary()

        self.assertEqual(self.target(Answer).answer_text, "answer 1")

    def test_reports_and_the_manifest_carry_counts_and_names_but_never_a_value(
        self,
    ) -> None:
        final = self.final(
            courses_answer=[edit("courses_answer", answer_row(1), answer_text=SECRET)],
            courses_submission=[
                edit("courses_submission", submission_row(1), problems_comments=SECRET)
            ],
        )
        report, salt = self.plan(final)
        summary = json.dumps(report.summary())
        for value in (SECRET, "answer 1", "Learner 1", "learner1@example.invalid", "Pseudonym"):
            self.assertNotIn(value, summary)

        path = self.root / "manifest.json"
        write_manifest(report, salt, path)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        manifest = json.loads(path.read_text())
        entry = manifest["tables"]["courses_answer"]["entries"][0]
        self.assertEqual(
            (entry["source_id"], entry["target_id"], entry["kind"], list(entry["fields"])),
            (1, self.target(Answer).pk, "safe_update", ["answer_text"]),
        )
        self.assertEqual(entry["fields"]["answer_text"][0], "safe_update")
        for text in (path.read_text(), json.dumps(self.apply(path, final).summary())):
            for value in (SECRET, "answer 1", "Learner 1", "learner1@example.invalid"):
                self.assertNotIn(value, text)
        with self.assertRaises(FileExistsError):
            write_manifest(report, salt, path)

    def test_the_report_and_manifest_name_both_snapshots_and_the_database(self) -> None:
        final = self.changed()
        report, salt = self.plan(final)
        summary = report.summary()
        self.assertEqual(summary["source_sha256"], hashlib.sha256(final.read_bytes()).hexdigest())
        self.assertEqual(
            summary["baseline_sha256"], hashlib.sha256(self.baseline.read_bytes()).hexdigest()
        )
        binding = CmpHistoryImportBinding.objects.get(kind=BINDING_KIND)
        self.assertEqual(binding.source_sha256, summary["baseline_sha256"])
        self.assertTrue(summary["baseline_matches_binding"])

        path = self.root / "manifest.json"
        write_manifest(report, salt, path)
        manifest = json.loads(path.read_text())
        self.assertEqual(manifest["version"], MANIFEST_VERSION)
        self.assertEqual(
            (manifest["source_sha256"], manifest["baseline_sha256"]),
            (summary["source_sha256"], summary["baseline_sha256"]),
        )
        self.assertEqual(
            (manifest["binding_source_sha256"], manifest["target_uuid"]),
            (binding.source_sha256, str(binding.target_uuid)),
        )

        # A baseline that is not the snapshot the importer is bound to is
        # allowed, and the report says so.
        other = self.source(**history(courses_answer=[]))
        self.assertFalse(self.plan(final, old=other)[0].summary()["baseline_matches_binding"])

    def test_a_wal_sidecar_refuses_the_snapshot(self) -> None:
        final = self.changed()
        sidecar = Path(f"{final}-wal")
        sidecar.touch()
        self.addCleanup(sidecar.unlink, missing_ok=True)
        with self.assertRaises(CmpHistoryImportError) as refusal:
            self.plan(final)
        self.assertEqual(str(refusal.exception), "source-not-standalone")


class AliasTests(ReconciliationFixture):
    def load_collapsed_answers(self, first: str, second: str) -> Path:
        """Two CMP accounts folded onto one site account, so their two answers
        are one target row.  Returns the final snapshot, where both changed."""

        enrollments = [enrollment_row(1), enrollment_row(2, student_id=2)]
        submissions = [submission_row(1), submission_row(2, student_id=2, enrollment_id=2)]
        self.user_claims = {1: self.learner.pk, 2: self.learner.pk}
        self.load(
            courses_enrollment=enrollments,
            courses_submission=submissions,
            courses_answer=[
                answer_row(1),
                edit("courses_answer", answer_row(2, submission_id=2), answer_text="answer 1"),
            ],
        )
        claims = self.claims("courses_answer")
        self.assertEqual(claims[1], claims[2])
        return self.source(
            courses_enrollment=enrollments,
            courses_submission=submissions,
            courses_answer=[
                edit("courses_answer", answer_row(1), answer_text=first),
                edit("courses_answer", answer_row(2, submission_id=2), answer_text=second),
            ],
        )

    def test_two_cmp_rows_on_one_target_apply_once_when_they_agree(self) -> None:
        final = self.load_collapsed_answers("changed", "changed")
        report, _salt = self.plan(final)
        self.assertEqual(self.table(report, "courses_answer")["row_outcomes"], {"safe_update": 2})

        result = self.apply(self.manifest(final), final).summary()

        self.assertEqual((result["applied_rows_total"], result["already_applied_total"]), (1, 1))
        self.assertEqual(Answer.objects.get().answer_text, "changed")

    def test_two_cmp_rows_on_one_target_are_a_conflict_when_they_disagree(self) -> None:
        final = self.load_collapsed_answers("first", "second")
        report, _salt = self.plan(final)
        table = self.table(report, "courses_answer")
        self.assertEqual(table["row_outcomes"], {"conflict": 2})
        self.assertEqual(table["field_outcomes"], {"answer_text": {"alias_conflict": 2}})

        result = self.apply(self.manifest(final), final).summary()

        self.assertEqual(result["applied_rows_total"], 0)
        self.assertEqual(Answer.objects.get().answer_text, "answer 1")

    def test_a_row_that_resolves_only_through_a_slug_alias_is_reconciled(self) -> None:
        renamed = Course.objects.create(slug="ai-dev-tools-zoomcamp", title="AI Dev Tools")
        aliased = [
            Cohort.objects.create(
                course=renamed, slug="ai-dev-tools-zoomcamp-2026", identifier="2026", year=2026
            ),
            Cohort.objects.create(
                course=self.family, slug="media-2026", identifier="2026", year=2026
            ),
        ]
        self.assertEqual(
            [cohort.slug for cohort in aliased], ["ai-dev-tools-zoomcamp-2026", "media-2026"]
        )
        enrollments = [
            enrollment_row(1),
            enrollment_row(2, course_id=2),
            enrollment_row(3, course_id=3),
        ]
        self.baseline = self.source(
            courses_course=[(1, "de-zoomcamp-2025"), (2, "ai-dev-tools-2026"), (3, "old-media")],
            courses_enrollment=enrollments,
        )
        # The same reviewed corrections the history importer is run with.
        aliases: dict[str, dict[str, Any]] = {
            "renamed family": {"family_slug_overrides": {"ai-dev-tools": "ai-dev-tools-zoomcamp"}},
            "renamed cohort": {"cohort_slug_overrides": {"old-media": "media-2026"}},
        }
        # The second pass rescans, so the cohort the first alias could not name
        # is walked again -- what an operator does after adding a correction.
        for overrides in aliases.values():
            self.run_import(self.baseline, rescan_source=True, **overrides)

        for label, overrides in aliases.items():
            with self.subTest(label):
                source_id = 2 if label == "renamed family" else 3
                final = self.source(
                    courses_course=[
                        (1, "de-zoomcamp-2025"),
                        (2, "ai-dev-tools-2026"),
                        (3, "old-media"),
                    ],
                    courses_enrollment=[
                        edit("courses_enrollment", row, display_name="Renamed")
                        if row[0] == source_id
                        else row
                        for row in enrollments
                    ],
                )
                self.assertEqual(
                    self.target(Enrollment, source_id).display_name, f"Pseudonym {source_id}"
                )

                self.apply(self.manifest(final, **overrides), final, **overrides).summary()

                self.assertEqual(self.target(Enrollment, source_id).display_name, "Renamed")
                # Without its alias the row names a cohort this database does
                # not hold: never examined, never written.
                report, _salt = self.plan(final, tables=["courses_enrollment"])
                table = self.table(report, "courses_enrollment")
                self.assertEqual(table["unresolved"], {"cohort": 2})
                self.assertEqual(table["row_outcomes"], {})

    def test_excluded_cohorts_and_test_campaigns_stay_out(self) -> None:
        """The owner-deferred legacy cohorts and the test campaign were never
        imported, so nothing of theirs is claimed -- and nothing is reconciled."""

        deferred = registration_row(3, course_id=2)
        tester = registration_row(2, campaign_id=2, email="tester@example.invalid")
        rows = [registration_row(1), tester, deferred]
        self.baseline = self.source(
            courses_course=[(1, "de-zoomcamp-2025"), (2, "ai-bootcamp-2025")],
            courses_registrationcampaign=[(1, "de-zoomcamp", 1), (2, "cmp-test-campaign", 2)],
            courses_courseregistration=rows,
        )
        imported = self.run_import(self.baseline)
        self.assertEqual(
            self.report(imported, "courses_courseregistration")["unresolved"],
            {"campaign": 1, "cohort": 1},
        )
        final = self.source(
            courses_course=[(1, "de-zoomcamp-2025"), (2, "ai-bootcamp-2025")],
            courses_registrationcampaign=[(1, "de-zoomcamp", 1), (2, "cmp-test-campaign", 2)],
            courses_courseregistration=[
                edit("courses_courseregistration", row, company_name=f"Acme {row[0]}")
                for row in rows
            ],
        )
        report, _salt = self.plan(final)
        table = self.table(report, "courses_courseregistration")
        self.assertEqual(
            (table["unclaimed_in_new"], table["row_outcomes"]), (2, {"safe_update": 1})
        )

        self.apply(self.manifest(final), final).summary()

        self.assertEqual(
            [r.company_name for r in CourseRegistration.objects.order_by("pk")], ["Acme 1"]
        )
        self.assertEqual(len(self.claims("courses_courseregistration")), 1)


class ApplyTests(LoadedHistory):
    def test_apply_writes_the_reviewed_fields_of_every_history_table(self) -> None:
        self.two_learners()
        self.load(**full_history())
        final = self.source(**edited_history())
        report, _salt = self.plan(final)
        for table in TABLE_ORDER:
            self.assertEqual(self.table(report, table)["row_outcomes"], {"safe_update": 1}, table)

        result = self.apply(self.manifest(final), final).summary()

        self.assertEqual(result["applied_rows_total"], len(TABLE_ORDER))
        self.assertEqual(result["applied_fields_total"], len(TABLE_ORDER))
        self.assertEqual(result["drifted_total"], 0)
        for model, (name, value) in FINAL_TARGETS.items():
            self.assertEqual(getattr(self.target(model), name), value, model.__name__)

    def test_apply_touches_only_the_reviewed_fields(self) -> None:
        """No ``save()`` -- so neither ``CourseRegistration.save()`` nor
        ``Enrollment.save()`` runs -- no signal, no email, and not one claim,
        progress row or binding entry created, edited or removed."""

        blank = [edit("courses_enrollment", enrollment_row(1), display_name="")]
        uncoursed = [registration_row(1, course_id=None)]
        self.load(**history(courses_courseregistration=uncoursed, courses_enrollment=blank))
        self.campaign.current_course = self.cohort
        self.campaign.save(update_fields=["current_course"])
        final = self.source(
            courses_courseregistration=[
                edit(
                    "courses_courseregistration",
                    registration_row(1, course_id=None),
                    company_name="Acme",
                )
            ],
            courses_enrollment=[
                edit(
                    "courses_enrollment",
                    enrollment_row(1),
                    display_name="",
                    certificate_url=LATE_CERTIFICATE,
                )
            ],
            courses_answer=[edit("courses_answer", answer_row(1), answer_text="changed")],
        )
        path = self.manifest(final)
        before = bookkeeping()
        seen: list[Any] = []

        def record(sender: Any, **_kwargs: Any) -> None:
            seen.append(sender)

        post_save.connect(record, dispatch_uid="reconciliation-test-post-save")
        pre_save.connect(record, dispatch_uid="reconciliation-test-pre-save")
        try:
            result = self.apply(path, final)
        finally:
            post_save.disconnect(dispatch_uid="reconciliation-test-post-save")
            pre_save.disconnect(dispatch_uid="reconciliation-test-pre-save")

        self.assertEqual(result.summary()["applied_rows_total"], 3)
        registration = self.target(CourseRegistration)
        self.assertEqual(registration.company_name, "Acme")
        self.assertIsNone(registration.course_id)  # save() would fill it
        enrollment = self.target(Enrollment)
        self.assertEqual(enrollment.display_name, "")  # save() would invent one
        self.assertEqual(enrollment.certificate_url, LATE_CERTIFICATE)
        self.assertEqual(enrollment.enrollment_date, MOMENT_UTC)  # an untouched stamp
        self.assertEqual(self.target(Answer).answer_text, "changed")
        self.assertEqual(seen, [])
        self.assertEqual(mail.outbox, [])
        self.assertEqual(bookkeeping(), before)

    def test_a_native_change_after_planning_skips_the_row_and_leaves_it_whole(
        self,
    ) -> None:
        final = self.load_two_registrations()
        path = self.manifest(final)
        first = self.target(CourseRegistration, 1)
        CourseRegistration.objects.filter(pk=first.pk).update(company_name="Native Inc")

        result = self.apply(path, final).summary()

        self.assertEqual((result["applied_rows_total"], result["drifted_total"]), (1, 1))
        first.refresh_from_db()
        self.assertEqual(first.company_name, "Native Inc")
        self.assertEqual(self.target(CourseRegistration, 2).company_name, "Acme 2")
        # A fresh plan shows the stale row as the conflict it now is.
        table = self.table(self.plan(final)[0], "courses_courseregistration")
        self.assertEqual(table["row_outcomes"], {"already_applied": 1, "conflict": 1})

    def test_a_row_set_to_the_final_value_after_planning_is_already_applied(self) -> None:
        final = self.load_two_registrations()
        path = self.manifest(final)
        CourseRegistration.objects.filter(pk=self.target(CourseRegistration, 1).pk).update(
            company_name="Acme 1"
        )

        result = self.apply(path, final).summary()

        self.assertEqual((result["applied_rows_total"], result["already_applied_total"]), (1, 1))
        self.assertEqual(self.target(CourseRegistration, 2).company_name, "Acme 2")

    def test_a_replay_writes_nothing_and_a_fresh_plan_sees_already_applied(self) -> None:
        final = self.load_two_registrations()
        path = self.manifest(final)
        self.apply(path, final).summary()

        replay = self.apply(path, final).summary()

        self.assertEqual((replay["applied_rows_total"], replay["already_applied_total"]), (0, 2))
        table = self.table(self.plan(final)[0], "courses_courseregistration")
        self.assertEqual(table["row_outcomes"], {"already_applied": 2})
        self.assertEqual(table["field_outcomes"], {"company_name": {"already_applied": 2}})

    def test_reviewed_conflicts_are_never_written(self) -> None:
        final = self.load_two_registrations()
        CourseRegistration.objects.filter(pk=self.target(CourseRegistration, 1).pk).update(
            company_name="Native Inc"
        )
        path = self.manifest(final)  # row 1 a conflict, row 2 safe_update

        result = self.apply(path, final).summary()

        self.assertEqual(result["applied_rows_total"], 1)
        table = next(
            item for item in result["tables"] if item["table"] == "courses_courseregistration"
        )
        self.assertEqual((table["applied_rows"], table["skipped_reviewed"]), (1, {"conflict": 1}))
        self.assertEqual(self.target(CourseRegistration, 1).company_name, "Native Inc")
        self.assertEqual(self.target(CourseRegistration, 2).company_name, "Acme 2")

    def test_apply_is_refused_when_a_snapshot_changed_since_the_plan(self) -> None:
        def append_row(path: Path) -> None:
            connection = sqlite3.connect(path)
            connection.execute("insert into courses_homework values (99, 1, 'extra')")
            connection.commit()
            connection.close()

        for which, code in (
            ("final", "source-changed-since-plan"),
            ("baseline", "baseline-changed-since-plan"),
        ):
            with self.subTest(which=which):
                final = self.changed()
                path = self.manifest(final)
                old = self.baseline
                if which == "baseline":
                    old = Path(shutil.copy(self.baseline, self.root / "baseline-copy.db"))
                    append_row(old)
                else:
                    append_row(final)
                self.assert_refused(code, path, final, old)

    def test_apply_is_refused_when_the_database_or_a_claim_moved(self) -> None:
        final = self.changed()
        path = self.manifest(final)
        answer = self.target(Answer)

        def rebind() -> None:
            CmpHistoryImportBinding.objects.filter(kind=BINDING_KIND).update(source_sha256="0" * 64)

        def move_elsewhere() -> None:
            CmpHistoryImportBinding.objects.update(target_uuid=uuid.uuid4())

        def repoint_claim() -> None:
            CmpHistoryClaim.objects.filter(table="courses_answer").update(
                target_id=answer.pk + 10**6
            )

        for code, mutate in (
            ("binding-changed-since-plan", rebind),
            ("target-database-differs", move_elsewhere),
            ("claims-changed-since-plan", repoint_claim),
        ):
            with self.subTest(code=code), transaction.atomic():
                mutate()
                with self.assertRaises(CmpHistoryImportError) as refusal:
                    self.apply(path, final)
                self.assertEqual(str(refusal.exception), code)
                self.assertEqual(Answer.objects.get().answer_text, "answer 1")
                transaction.set_rollback(True)

    def test_apply_is_refused_when_the_built_row_no_longer_matches_the_review(self) -> None:
        """The Wrapped entry's ``courses`` JSON is re-pointed through the
        enrollment claims at build time.  A claim that vanished since planning
        changes what this apply would rebuild, so the plan is no longer the
        reviewed one."""

        courses = json.dumps([{"slug": "de-zoomcamp-2025", "score": 9, "enrollment_id": 1}])
        self.load(
            **history(
                courses_userwrappedstatistics=[
                    edit("courses_userwrappedstatistics", user_wrapped_row(1), courses=courses)
                ]
            )
        )
        final = self.source(
            **history(
                courses_userwrappedstatistics=[
                    edit(
                        "courses_userwrappedstatistics",
                        user_wrapped_row(1),
                        courses=courses,
                        total_points=43,
                    )
                ]
            )
        )
        path = self.manifest(final)
        CmpHistoryClaim.objects.filter(table="courses_enrollment").delete()

        with self.assertRaises(CmpHistoryImportError) as refusal:
            self.apply(path, final)

        self.assertEqual(str(refusal.exception), "plan-stale")
        self.assertEqual(self.target(UserWrappedStatistics).total_points, 42)

    def test_a_manifest_that_is_not_the_reviewed_shape_is_refused(self) -> None:
        final = self.changed()
        good = json.loads(self.manifest(final).read_text())

        def rewritten(change: Callable[[dict[str, Any]], None]) -> Path:
            payload = json.loads(json.dumps(good))
            change(payload)
            path = self.root / f"rewritten-{len(list(self.root.iterdir()))}.json"
            path.write_text(json.dumps(payload))
            return path

        def answer_entry(payload: dict[str, Any]) -> dict[str, Any]:
            return payload["tables"]["courses_answer"]["entries"][0]

        def old_version(payload: dict[str, Any]) -> None:
            payload["version"] = MANIFEST_VERSION - 1

        def untrusted_field(payload: dict[str, Any]) -> None:
            answer_entry(payload)["fields"]["email_confirmation_token"] = [
                "safe_update",
                "0" * 64,
                "1" * 64,
                "2" * 64,
            ]

        def forbidden_table(payload: dict[str, Any]) -> None:
            payload["tables"]["django_session"] = {"entries": []}

        def boolean_id(payload: dict[str, Any]) -> None:
            answer_entry(payload)["target_id"] = True

        def untyped_kind(payload: dict[str, Any]) -> None:
            answer_entry(payload)["kind"] = "whatever"

        def empty_row(payload: dict[str, Any]) -> None:
            answer_entry(payload)["fields"] = {}

        def mislabelled_field(payload: dict[str, Any]) -> None:
            answer_entry(payload)["fields"]["answer_text"][0] = "conflict"

        def forged_target_digest(payload: dict[str, Any]) -> None:
            # ``safe_update`` means "the target holds the baseline value".  A
            # digest claiming otherwise must not be able to aim a write at a
            # row that was edited natively.
            answer_entry(payload)["fields"]["answer_text"][3] = "0" * 64

        self.assert_refused("manifest-unreadable", self.root / "missing.json", final)
        for code, change in (
            ("manifest-version-unsupported", old_version),
            ("manifest-invalid", untrusted_field),
            ("manifest-invalid", forbidden_table),
            ("manifest-invalid", boolean_id),
            ("manifest-invalid", untyped_kind),
            ("manifest-invalid", empty_row),
            ("manifest-invalid", mislabelled_field),
            ("manifest-invalid", forged_target_digest),
        ):
            with self.subTest(code=code, change=change.__name__):
                self.assert_refused(code, rewritten(change), final)

    def test_a_forged_safe_row_cannot_overwrite_a_native_edit(self) -> None:
        """The manifest rewritten to call a native edit safe, as someone holding
        it would have to: kind, outcome, and both the target and the "old"
        digests set to the native value's.  The old value is proved against the
        snapshot, not against the manifest, so nothing is written."""

        final = self.changed()
        Answer.objects.update(answer_text="native edit")
        forged = self.root / "forged.json"
        payload = json.loads(self.manifest(final).read_text())
        entry = payload["tables"]["courses_answer"]["entries"][0]
        native = entry["fields"]["answer_text"][3]  # the digest of the native value
        entry["kind"] = "safe_update"
        entry["fields"]["answer_text"] = [
            "safe_update",
            native,
            entry["fields"]["answer_text"][2],
            native,
        ]
        forged.write_text(json.dumps(payload))

        with self.assertRaises(CmpHistoryImportError) as refusal:
            self.apply(forged, final)

        self.assertEqual(str(refusal.exception), "plan-stale")
        self.assertEqual(Answer.objects.get().answer_text, "native edit")

    def test_a_failure_mid_apply_rolls_back_every_row(self) -> None:
        final = self.load_two_registrations()
        path = self.manifest(final)
        real = models.QuerySet.update
        calls: list[int] = []

        def flaky(queryset: models.QuerySet, **values: Any) -> int:
            calls.append(1)
            if len(calls) == 2:
                raise RuntimeError("simulated crash mid-apply")
            return real(queryset, **values)

        with (
            mock.patch.object(models.QuerySet, "update", flaky),
            self.assertRaises(RuntimeError),
        ):
            self.apply(path, final)

        self.assertEqual(len(calls), 2)
        self.assertEqual(
            [r.company_name for r in CourseRegistration.objects.order_by("pk")], ["", ""]
        )
