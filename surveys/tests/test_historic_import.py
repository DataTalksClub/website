"""Importer contract on synthetic fixtures only; no real survey data in the repo."""

import csv
import hashlib
import json
import tempfile
from pathlib import Path
from unittest import mock

from django.test import TestCase
from django.urls import reverse

from scripts.prod import import_community_surveys as importer
from scripts.prod.community_surveys.schema import Edition
from surveys.models import Survey, SurveyResponse

HEADER = [
    "Timestamp",
    "Leave your email for the synthetic draw",
    "Role?",
    "Tools (Select all that apply)",
    "Anything else?",
    "Empty column",
]
ROWS = [
    ["1/2/2025 10:00:00", "a@example.test", "Engineer", "Spark, Airflow", "free text", ""],
    ["1/3/2025 11:30:00", "", "Engineer", "Spark", "", ""],
    ["12/31/2025 23:59:59", "b@example.test", "Analyst", "", "", ""],
]


def _edition(rows=3, emails=2):
    digest = hashlib.sha256(json.dumps(HEADER, ensure_ascii=False).encode()).hexdigest()
    return Edition(
        edition="2099-2100",
        title="Synthetic edition",
        filename="synthetic.csv",
        expected_rows=rows,
        expected_columns=len(HEADER),
        header_sha256=digest,
        email_columns=(1,),
        email_purpose="raffle",
        expected_email_cells=emails,
        text_columns=(4,),
        extra_multiple_columns=(),
    )


class ImporterTests(TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.write(ROWS)

    def write(self, rows):
        with (Path(self.dir.name) / "synthetic.csv").open("w", newline="", encoding="utf-8") as f:
            csv.writer(f).writerows([HEADER, *rows])

    def run_import(self, edition=None, apply=True):
        with mock.patch.object(importer, "EDITIONS", (edition or _edition(),)):
            return importer.run(source_dir=Path(self.dir.name), apply=apply)

    def test_dry_run_reports_omissions_and_writes_nothing(self):
        report = self.run_import(apply=False)["editions"][0]
        self.assertEqual(Survey.objects.count(), 0)
        self.assertEqual(report["source_rows"], 3)
        self.assertEqual(report["omitted"]["email_cells"], 2)
        self.assertEqual(report["omitted"]["empty_columns"], 1)
        self.assertEqual(report["questions_by_kind"], {"single": 1, "multiple": 1, "text": 1})
        self.assertNotIn("example.test", json.dumps(report))

    def test_apply_imports_closed_edition_without_emails_and_is_idempotent(self):
        self.run_import()
        report = self.run_import()["editions"][0]
        self.assertEqual(report["database"], {"before": 3, "created": 0, "after": 3})
        survey = Survey.objects.get()
        self.assertEqual(
            (survey.status, survey.edition, survey.results_public), ("closed", "2099-2100", True)
        )
        self.assertEqual(SurveyResponse.objects.count(), 3)
        self.assertFalse(SurveyResponse.objects.exclude(contact_email="").exists())
        self.assertFalse(SurveyResponse.objects.exclude(edit_token_digest=None).exists())
        dump = json.dumps([r.answers for r in SurveyResponse.objects.all()])
        dump += json.dumps(survey.draft_definition)
        self.assertNotIn("example.test", dump)
        first = SurveyResponse.objects.order_by("submitted_at").first()
        assert first is not None
        self.assertEqual(first.submitted_at.isoformat(), "2025-01-02T10:00:00+00:00")
        self.assertEqual(first.answers["c003"], ["Spark", "Airflow"])

    def test_refuses_schema_row_count_email_and_definition_drift(self):
        for edition, code in (
            (_edition(rows=4), "row_count_mismatch"),
            (_edition(emails=1), "email_cell_count_mismatch"),
            (
                Edition(**{**_edition().__dict__, "header_sha256": "0" * 64}),
                "source_schema_changed",
            ),
        ):
            with self.subTest(code=code), self.assertRaises(importer.SurveyImportFailure) as ctx:
                self.run_import(edition)
            self.assertEqual(str(ctx.exception), code)
        self.assertEqual(SurveyResponse.objects.count(), 0)

    def test_public_results_are_aggregate_only_and_fold_rare_options(self):
        self.run_import()
        page = self.client.get(reverse("surveys:results", args=["community-survey-2099-2100"]))
        self.assertContains(page, "3 responses")
        self.assertContains(page, "fewer than 5 each")
        self.assertNotContains(page, "free text")
        self.assertNotContains(page, "example.test")
        self.assertEqual(self.client.get("/surveys/community-survey-2099-2100/").status_code, 200)
        self.assertEqual(
            self.client.post("/surveys/community-survey-2099-2100/", {}).status_code, 200
        )
        self.assertEqual(SurveyResponse.objects.count(), 3)

    def test_results_not_public_for_other_surveys(self):
        Survey.objects.create(slug="private-one", title="x", status="closed")
        self.assertEqual(self.client.get("/surveys/private-one/results/").status_code, 404)
