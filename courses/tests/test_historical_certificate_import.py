"""Tests for restoring missing cohort certificates from zoomcamp-scoring CSVs."""

from __future__ import annotations

import tempfile
from pathlib import Path

from django.test import TestCase

from courses.models import Cohort, Course, Enrollment, User
from courses.services.historical_certificate_import import import_historical_certificates


class HistoricalCertificateImportTests(TestCase):
    def setUp(self) -> None:
        self.course = Course.objects.create(slug="de-zoomcamp", title="Data Engineering Zoomcamp")
        self.cohort = Cohort.objects.create(
            course=self.course,
            slug="de-zoomcamp-2024",
            identifier="2024",
            year=2024,
            title="DE Zoomcamp 2024",
            visible=True,
        )
        self.existing_user = User.objects.create_user(
            username="existing_grad", email="existing@example.com"
        )
        self.existing_enrollment = Enrollment.objects.create(
            student=self.existing_user,
            course=self.cohort,
            display_name="Existing Grad",
            certificate_url="",
        )
        self.already_cert_user = User.objects.create_user(
            username="already_cert", email="already@example.com"
        )
        self.already_cert_enrollment = Enrollment.objects.create(
            student=self.already_cert_user,
            course=self.cohort,
            display_name="Already Cert",
            certificate_url="https://certificate.datatalks.club/dezoomcamp/2024/original.pdf",
        )

    def test_dry_run_apply_idempotency_and_never_overwrites_existing_url(self) -> None:
        h1 = "a" * 40
        h2 = "b" * 40
        h3 = "c" * 40
        with tempfile.TemporaryDirectory() as tmp:
            csv_path = Path(tmp) / "graduates-01.csv"
            csv_path.write_text(
                "email,name,hash\n"
                f"rick@astley.com,Rick Astley,{h1}\n"
                f"EXISTING@example.com,Existing Person,{h1}\n"
                f"already@example.com,Already Person,{h2}\n"
                f"newgrad@example.com,New Person,{h3}\n"
                f"newgrad@example.com,New Person Dup,{h3}\n",
                encoding="utf-8",
            )

            dry = import_historical_certificates(
                cohort_slug="de-zoomcamp-2024",
                csv_path=csv_path,
                url_prefix="dezoomcamp/2024",
                apply=False,
            )
            self.assertFalse(dry.applied)
            self.assertEqual(dry.skipped_smoke_rows, 1)
            self.assertEqual(dry.graduates_unique, 3)
            self.assertEqual(dry.users_created, 1)
            self.assertEqual(dry.enrollments_created, 1)
            self.assertEqual(dry.certificates_set, 2)
            self.assertEqual(dry.certificates_already_present, 1)

            applied = import_historical_certificates(
                cohort_slug="de-zoomcamp-2024",
                csv_path=csv_path,
                url_prefix="dezoomcamp/2024",
                apply=True,
            )
            self.assertTrue(applied.applied)
            self.assertEqual(applied.certificates_set, 2)
            self.assertEqual(applied.certificates_already_present, 1)

            replay = import_historical_certificates(
                cohort_slug="de-zoomcamp-2024",
                csv_path=csv_path,
                url_prefix="dezoomcamp/2024",
                apply=True,
            )
            self.assertEqual(replay.certificates_set, 0)
            self.assertEqual(replay.certificates_already_present, 3)

        self.existing_enrollment.refresh_from_db()
        self.assertEqual(
            self.existing_enrollment.certificate_url,
            f"https://certificate.datatalks.club/dezoomcamp/2024/{h1}.pdf",
        )
        self.already_cert_enrollment.refresh_from_db()
        self.assertEqual(
            self.already_cert_enrollment.certificate_url,
            "https://certificate.datatalks.club/dezoomcamp/2024/original.pdf",
        )
        new_user = User.objects.get(identity__normalized_email="newgrad@example.com")
        self.assertFalse(new_user.has_usable_password())
        new_enr = Enrollment.objects.get(student=new_user, course=self.cohort)
        self.assertEqual(
            new_enr.certificate_url,
            f"https://certificate.datatalks.club/dezoomcamp/2024/{h3}.pdf",
        )
