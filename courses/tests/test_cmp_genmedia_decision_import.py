import json
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory

from community_base.jobs.models import JobIntent
from django.test import override_settings

from courses.genmedia_policy import CAMPAIGN_SLUG
from courses.models import CourseRegistration
from courses.services.cmp_genmedia_decision_import import import_cmp_genmedia_decisions
from courses.tests.registration_campaign_base import RegistrationCampaignBase
from courses.tests.test_application_notifications import (
    approved_deliveries,
    rejected_deliveries,
)

APPLIED_ON = datetime(2026, 11, 20, 9, 30, tzinfo=UTC)


@override_settings(REGISTRATION_REQUIRES_ACCOUNT=False)
class CmpGenmediaDecisionImportTests(RegistrationCampaignBase):
    def setUp(self):
        super().setUp()
        self.campaign.slug = CAMPAIGN_SLUG
        self.campaign.requires_approval = True
        self.campaign.save(update_fields=["slug", "requires_approval"])
        self.scratch = TemporaryDirectory(dir=Path(".tmp"))
        self.addCleanup(self.scratch.cleanup)

    def registration(self, *, email, country, created_at=APPLIED_ON):
        row = CourseRegistration.objects.create(
            campaign=self.campaign,
            course=self.course,
            email=email,
            name="Test Applicant",
            country=country,
            region="",
            role=CourseRegistration.Role.ML_ENGINEER,
            status=CourseRegistration.Status.PENDING,
        )
        CourseRegistration.objects.filter(pk=row.pk).update(created_at=created_at)
        row.refresh_from_db()
        return row

    def export(self, *rows):
        path = Path(self.scratch.name) / "cmp.json"
        path.write_text(json.dumps({"registrations": list(rows)}), encoding="utf-8")
        return path

    def cmp_row(self, email, status, created_at="2026-11-20T08:00:00Z"):
        return {"id": 1, "email": email, "status": status, "created_at": created_at}

    def test_records_cmp_rejection_of_the_same_application_without_mail(self):
        rejected = self.registration(email="Rejected@Example.test", country="Nigeria")
        source = self.export(self.cmp_row(" rejected@example.test", "rejected"))
        mail_before = JobIntent.objects.filter(handler="cb_mail.deliver").count()

        result = import_cmp_genmedia_decisions(source, apply=True)

        rejected.refresh_from_db()
        self.assertEqual(rejected.status, CourseRegistration.Status.REJECTED)
        self.assertEqual(result.recorded_rejected, 1)
        self.assertEqual(result.policy_disagreements, 0)
        self.assertEqual(result.registration_ids, [rejected.pk])
        self.assertEqual(JobIntent.objects.filter(handler="cb_mail.deliver").count(), mail_before)
        self.assertEqual(rejected_deliveries().count(), 0)

    def test_a_newer_site_application_and_an_unknown_one_stay_pending(self):
        reapplied = self.registration(
            email="reapplied@example.test",
            country="United States",
            created_at=datetime(2026, 12, 7, 12, tzinfo=UTC),
        )
        unknown = self.registration(email="unknown@example.test", country="Pakistan")
        cmp_pending = self.registration(email="waiting@example.test", country="Germany")
        source = self.export(
            self.cmp_row("reapplied@example.test", "approved", "2026-11-17T10:00:00Z"),
            self.cmp_row("waiting@example.test", "pending"),
        )

        result = import_cmp_genmedia_decisions(source, apply=True)

        for row in (reapplied, unknown, cmp_pending):
            row.refresh_from_db()
            self.assertEqual(row.status, CourseRegistration.Status.PENDING)
        self.assertEqual(
            (result.site_newer_application, result.cmp_absent, result.cmp_pending),
            (1, 1, 1),
        )
        self.assertEqual(approved_deliveries().count(), 0)

    def test_dry_run_writes_nothing_and_apply_is_idempotent(self):
        approved = self.registration(email="approved@example.test", country="Germany")
        source = self.export(self.cmp_row("approved@example.test", "approved"))

        preview = import_cmp_genmedia_decisions(source)
        approved.refresh_from_db()
        self.assertEqual(approved.status, CourseRegistration.Status.PENDING)
        self.assertEqual(preview.recorded_approved, 1)

        import_cmp_genmedia_decisions(source, apply=True)
        again = import_cmp_genmedia_decisions(source, apply=True)

        approved.refresh_from_db()
        self.assertEqual(approved.status, CourseRegistration.Status.APPROVED)
        self.assertEqual((again.site_pending, again.recorded_approved), (0, 0))
        self.assertEqual(approved_deliveries().count(), 0)
