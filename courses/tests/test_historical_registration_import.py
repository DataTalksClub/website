from __future__ import annotations

import csv
import json
import tempfile
import zipfile
from datetime import UTC, datetime
from pathlib import Path

from django.test import TestCase

from courses.models import Cohort, Course, CourseRegistration, RegistrationCampaign
from courses.services.historical_registration_import import (
    import_historical_course_registrations,
    parse_mailchimp_export_tags,
)


class HistoricalRegistrationImportTests(TestCase):
    def setUp(self) -> None:
        self.de = Course.objects.create(slug="de-zoomcamp", title="Data Engineering Zoomcamp")
        self.de_2022 = Cohort.objects.create(
            course=self.de,
            slug="de-zoomcamp-2022",
            identifier="2022",
            year=2022,
            title="Data Engineering Zoomcamp 2022",
            finished=True,
        )
        self.de_2026 = Cohort.objects.create(
            course=self.de,
            slug="de-zoomcamp-2026",
            identifier="2026",
            year=2026,
            title="Data Engineering Zoomcamp 2026",
            finished=True,
        )
        self.active_campaign = RegistrationCampaign.objects.create(
            slug="de-zoomcamp",
            title="Data Engineering Zoomcamp",
            current_course=None,
            is_active=True,
        )

    def _write_csv(self, directory: Path, filename: str, rows: list[dict[str, str]]) -> Path:
        path = directory / filename
        fieldnames = [
            "email_address",
            "status",
            "tags",
            "timestamp_signup",
            "timestamp_opt",
            "last_changed",
            "merge_NAME",
        ]
        with path.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=fieldnames)
            writer.writeheader()
            for row in rows:
                writer.writerow({k: row.get(k, "") for k in fieldnames})
        return path

    def test_parse_mailchimp_export_tags_supports_json_objects_and_csv(self) -> None:
        self.assertEqual(
            parse_mailchimp_export_tags(
                json.dumps(
                    [{"id": 1, "name": "de-zoomcamp-2026"}, {"id": 2, "name": "de-zoomcamp"}]
                )
            ),
            ("de-zoomcamp-2026", "de-zoomcamp"),
        )
        self.assertEqual(
            parse_mailchimp_export_tags('"de-zoomcamp-1","de-zoomcamp"'),
            ("de-zoomcamp-1", "de-zoomcamp"),
        )

    def test_imports_deduped_per_cohort_preserves_timestamps_and_tags_batch(self) -> None:
        # Pre-existing registration for de-zoomcamp-2026 under active campaign must not duplicate.
        CourseRegistration.objects.create(
            campaign=self.active_campaign,
            course=self.de_2026,
            email="already@example.com",
        )

        with tempfile.TemporaryDirectory() as tmp:
            export_dir = Path(tmp)
            self._write_csv(
                export_dir,
                "DataTalks_subscribed.csv",
                [
                    {
                        "email_address": "Alice@Example.com",
                        "status": "subscribed",
                        "tags": json.dumps(
                            [
                                {"id": 1, "name": "de-zoomcamp"},
                                {"id": 2, "name": "de-zoomcamp-1"},
                                {"id": 3, "name": "de-zoomcamp-2026"},
                            ]
                        ),
                        "timestamp_signup": "2022-01-10T12:00:00+00:00",
                        "timestamp_opt": "2022-01-11T12:00:00+00:00",
                        "last_changed": "2026-01-01T00:00:00+00:00",
                        "merge_NAME": "Alice",
                    },
                    {
                        "email_address": "already@example.com",
                        "status": "subscribed",
                        "tags": json.dumps([{"id": 3, "name": "de-zoomcamp-2026"}]),
                        "timestamp_opt": "2025-11-01T00:00:00+00:00",
                    },
                ],
            )
            self._write_csv(
                export_dir,
                "DataTalks_unsubscribed.csv",
                [
                    {
                        "email_address": "alice@example.com",
                        "status": "unsubscribed",
                        "tags": json.dumps([{"id": 1, "name": "de-zoomcamp-1"}]),
                        "timestamp_opt": "2022-01-05T08:30:00+00:00",
                    },
                    {
                        "email_address": "bob@example.com",
                        "status": "unsubscribed",
                        "tags": json.dumps([{"id": 3, "name": "de-zoomcamp-2026"}]),
                        "timestamp_opt": "2025-12-01T10:00:00+00:00",
                        "merge_NAME": "Bob",
                    },
                ],
            )

            dry = import_historical_course_registrations(
                export_dir=export_dir, batch_tag="mc-test-batch", apply=False
            )
            self.assertFalse(dry.applied)
            self.assertEqual(dry.registrations_created_total, 3)
            self.assertEqual(dry.registrations_already_present_total, 1)
            self.assertEqual(CourseRegistration.objects.count(), 1)

            applied = import_historical_course_registrations(
                export_dir=export_dir, batch_tag="mc-test-batch", apply=True
            )
            self.assertTrue(applied.applied)
            self.assertEqual(applied.registrations_created_total, 3)
            self.assertEqual(applied.registrations_already_present_total, 1)

            # Re-running is a complete no-op.
            replay = import_historical_course_registrations(
                export_dir=export_dir, batch_tag="mc-test-batch", apply=True
            )
            self.assertEqual(replay.registrations_created_total, 0)
            self.assertEqual(replay.registrations_already_present_total, 4)

        self.assertEqual(CourseRegistration.objects.filter(course=self.de_2022).count(), 1)
        self.assertEqual(CourseRegistration.objects.filter(course=self.de_2026).count(), 3)

        # Earliest timestamp across duplicates is preserved on created_at.
        alice_2022 = CourseRegistration.objects.get(
            course=self.de_2022, email_normalized="alice@example.com"
        )
        self.assertEqual(alice_2022.created_at, datetime(2022, 1, 5, 8, 30, 0, tzinfo=UTC))
        self.assertEqual(alice_2022.source, "mc-test-batch")
        self.assertFalse(alice_2022.campaign.is_active)
        self.assertTrue(alice_2022.campaign.exclude_from_suggestions)
        self.assertIsNone(alice_2022.campaign.current_course)

        # Rollback by batch tag removes only imported rows.
        deleted, _ = CourseRegistration.objects.filter(source="mc-test-batch").delete()
        self.assertEqual(deleted, 3)
        self.assertEqual(CourseRegistration.objects.count(), 1)

    def test_imports_from_zip_archives_and_dedupes_against_existing(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            export_dir = Path(tmpdir)
            zip_path = export_dir / "2022-06-18-members_export.zip"
            with zipfile.ZipFile(zip_path, "w") as archive:
                sub_row = (
                    "precleanup@example.com,2021-12-15 09:00:00,"
                    '2021-12-15 09:05:00,2022-05-01 00:00:00,"""de-zoomcamp"",""de-zoomcamp-1"""\n'
                )
                archive.writestr(
                    "subscribed_members_export.csv",
                    '"Email Address",OPTIN_TIME,CONFIRM_TIME,LAST_CHANGED,TAGS\n' + sub_row,
                )
                unsub_row = (
                    "unsub-pre@example.com,2021-12-20 11:30:00,,"
                    '2022-05-01 00:00:00,"""de-zoomcamp"""\n'
                )
                archive.writestr(
                    "unsubscribed_members_export.csv",
                    '"Email Address",OPTIN_TIME,CONFIRM_TIME,LAST_CHANGED,TAGS\n' + unsub_row,
                )

            report = import_historical_course_registrations(
                export_dir=export_dir, batch_tag="mc-pre2022", apply=True
            )
            self.assertEqual(report.registrations_created_total, 2)
            self.assertEqual(report.registrations_already_present_total, 0)
            self.assertEqual(
                report.files_read,
                (
                    "2022-06-18-members_export.zip:subscribed_members_export.csv",
                    "2022-06-18-members_export.zip:unsubscribed_members_export.csv",
                ),
            )

        pre = CourseRegistration.objects.get(
            course=self.de_2022, email_normalized="precleanup@example.com"
        )
        self.assertEqual(pre.created_at, datetime(2021, 12, 15, 9, 0, 0, tzinfo=UTC))
        self.assertTrue(pre.accepted_newsletter)
        self.assertEqual(pre.source, "mc-pre2022")

        unsub = CourseRegistration.objects.get(
            course=self.de_2022, email_normalized="unsub-pre@example.com"
        )
        self.assertEqual(unsub.created_at, datetime(2021, 12, 20, 11, 30, 0, tzinfo=UTC))
        self.assertFalse(unsub.accepted_newsletter)
        self.assertEqual(unsub.source, "mc-pre2022")
