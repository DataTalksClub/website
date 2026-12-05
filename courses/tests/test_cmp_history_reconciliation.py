"""Synthetic tests for the read-only CMP history reconciliation plan."""

from __future__ import annotations

import json
import stat
import tempfile
from pathlib import Path

from courses.models import Answer, CmpHistoryClaim, CourseRegistration, Submission
from courses.services.cmp_history_reconciliation import (
    MUTABLE_TABLES,
    plan_reconciliation,
    write_manifest,
)
from courses.tests.test_cmp_learner_history_import import (
    HistoryImportFixture,
    answer_row,
    enrollment_row,
    registration_row,
    submission_row,
)


class ReconciliationPlanTests(HistoryImportFixture):
    def _rows(self, answer_text="answer 1", extra_answers=()):
        a = list(answer_row(1))
        a[1] = answer_text
        return {
            "courses_courseregistration": [registration_row(1)],
            "courses_enrollment": [enrollment_row(1)],
            "courses_submission": [submission_row(1)],
            "courses_answer": [tuple(a), *extra_answers],
        }

    def _import_old(self):
        old = self.source(**self._rows())
        self.run_import(old)
        return old

    def _plan(self, old, new, **kw):
        report, salt = plan_reconciliation(
            old, new, user_claims=self.user_claims, tables=["courses_answer"], **kw
        )
        return report.summary(), report, salt

    def _answer(self):
        return Answer.objects.get()

    def test_safe_update_when_target_still_equals_old(self) -> None:
        old = self._import_old()
        new = self.source(**self._rows("changed"))
        summary, _, _ = self._plan(old, new)
        table = summary["tables"][0]
        self.assertEqual(table["row_outcomes"], {"safe_update": 1})
        self.assertEqual(table["field_outcomes"]["answer_text"], {"safe_update": 1})
        self.assertTrue(summary["ready"])

    def test_native_edit_is_a_conflict_and_nothing_is_written(self) -> None:
        old = self._import_old()
        Answer.objects.update(answer_text="native edit")
        new = self.source(**self._rows("changed"))
        summary, _, _ = self._plan(old, new)
        self.assertEqual(summary["tables"][0]["row_outcomes"], {"conflict": 1})
        self.assertFalse(summary["ready"])
        self.assertEqual(self._answer().answer_text, "native edit")

    def test_already_applied_and_unchanged(self) -> None:
        old = self._import_old()
        Answer.objects.update(answer_text="changed")
        new = self.source(**self._rows("changed"))
        summary, _, _ = self._plan(old, new)
        self.assertEqual(summary["tables"][0]["row_outcomes"], {"already_applied": 1})
        same = self._plan(old, old)[0]["tables"][0]
        self.assertEqual((same["unchanged"], same["changed_rows"]), (1, 0))

    def test_source_delete_is_reported_and_never_applied(self) -> None:
        old = self._import_old()
        new = self.source(**{**self._rows(), "courses_answer": []})
        before = (Answer.objects.count(), CmpHistoryClaim.objects.count())
        summary, _, _ = self._plan(old, new)
        self.assertEqual(summary["tables"][0]["source_deleted"], 1)
        self.assertEqual(before, (Answer.objects.count(), CmpHistoryClaim.objects.count()))

    def test_missing_target_blocks_readiness(self) -> None:
        old = self._import_old()
        Answer.objects.all().delete()
        new = self.source(**self._rows("changed"))
        summary, _, _ = self._plan(old, new)
        self.assertEqual(summary["tables"][0]["target_missing"], 1)
        self.assertFalse(summary["ready"])

    def test_unclaimed_new_rows_are_counted_for_the_normal_importer(self) -> None:
        old = self._import_old()
        new = self.source(**self._rows(extra_answers=[answer_row(2)]))
        summary, _, _ = self._plan(old, new)
        self.assertEqual(summary["tables"][0]["unclaimed_in_new"], 1)

    def test_submission_and_registration_fields_and_no_writes(self) -> None:
        old = self._import_old()
        rows = self._rows()
        s = list(submission_row(1))
        s[2] = '["https://post.invalid/two"]'
        s[3] = 9.0
        rows["courses_submission"] = [tuple(s)]
        r = list(registration_row(1))
        r[3] = "Renamed"
        rows["courses_courseregistration"] = [tuple(r)]
        new = self.source(**rows)
        counts = (Submission.objects.count(), CourseRegistration.objects.count())
        report, _ = plan_reconciliation(old, new, user_claims=self.user_claims)
        by = {t.table: t for t in report.tables}
        self.assertEqual(
            set(by["courses_submission"].field_outcomes),
            {"learning_in_public_links", "time_spent_lectures"},
        )
        self.assertEqual(by["courses_courseregistration"].row_outcomes["safe_update"], 1)
        self.assertEqual(counts, (Submission.objects.count(), CourseRegistration.objects.count()))
        self.assertEqual(Submission.objects.get().time_spent_lectures, 3.5)

    def test_manifest_has_no_values_is_private_and_exclusive(self) -> None:
        old = self._import_old()
        new = self.source(**self._rows("SECRET-VALUE-42"))
        _, report, salt = self._plan(old, new)
        directory = Path(tempfile.mkdtemp())
        path = directory / "m.json"
        write_manifest(report, salt, path)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        text = path.read_text()
        self.assertNotIn("SECRET-VALUE-42", text)
        self.assertNotIn("answer 1", text)
        entry = json.loads(text)["tables"]["courses_answer"]["entries"][0]
        self.assertEqual(entry["fields"]["answer_text"][0], "safe_update")
        with self.assertRaises(FileExistsError):
            write_manifest(report, salt, path)

    def test_mutable_scope_excludes_unrelated_tables(self) -> None:
        self.assertNotIn("courses_enrollment", MUTABLE_TABLES)
        self.assertNotIn("courses_userwrappedstatistics", MUTABLE_TABLES)
