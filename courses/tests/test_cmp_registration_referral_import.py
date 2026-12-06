"""CMP registration referrals onto ``referred_by`` (the existing GenMedia invites)."""

from __future__ import annotations

import sqlite3
import tempfile
from pathlib import Path

from django.test import TestCase

from courses.models import Cohort, CourseRegistration, RegistrationCampaign
from courses.services.cmp_registration_referral_import import (
    CmpRegistrationReferralImportError,
    import_cmp_registration_referrals,
)
from courses.services.invite_links import campaign_inviter_counts


def _write_export(path: Path, campaigns, registrations) -> None:
    connection = sqlite3.connect(path)
    connection.executescript(
        """
        CREATE TABLE courses_registrationcampaign (id INTEGER PRIMARY KEY, slug TEXT);
        CREATE TABLE courses_courseregistration (
            id INTEGER PRIMARY KEY, campaign_id INTEGER, email TEXT, referred_by_id INTEGER
        );
        """
    )
    connection.executemany("INSERT INTO courses_registrationcampaign VALUES (?, ?)", campaigns)
    connection.executemany(
        "INSERT INTO courses_courseregistration VALUES (?, ?, ?, ?)", registrations
    )
    connection.commit()
    connection.close()


class CmpRegistrationReferralImportTests(TestCase):
    def setUp(self):
        genmedia_cohort = Cohort.objects.create(
            slug="production-ai-agents-generative-media-2026", title="GenMedia 2026"
        )
        self.genmedia = RegistrationCampaign.objects.create(
            slug="production-ai-agents-generative-media",
            title="GenMedia",
            current_course=genmedia_cohort,
            requires_approval=True,
        )
        llm_cohort = Cohort.objects.create(slug="llm-zoomcamp-2026", title="LLM Zoomcamp 2026")
        self.llm = RegistrationCampaign.objects.create(
            slug="llm-zoomcamp", title="LLM Zoomcamp", current_course=llm_cohort
        )
        self.inviter = CourseRegistration.objects.create(
            campaign=self.genmedia, email="inviter@example.com"
        )
        self.invitee = CourseRegistration.objects.create(
            campaign=self.genmedia, email="invitee@example.com"
        )
        self.xsell = CourseRegistration.objects.create(
            campaign=self.llm, email="inviter@example.com"
        )
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.export = self.directory / "cmp.db"
        _write_export(
            self.export,
            campaigns=[(10, "production-ai-agents-generative-media"), (20, "llm-zoomcamp")],
            registrations=[
                (1, 10, "Inviter@Example.com", None),
                (2, 10, "invitee@example.com", 1),  # GenMedia invite
                (3, 20, "inviter@example.com", 1),  # cross-sell from GenMedia
                (4, 10, "gone@example.com", 1),  # not on the website
            ],
        )

    def test_dry_run_counts_and_writes_nothing(self):
        result = import_cmp_registration_referrals(self.export)
        self.assertEqual(result.source_referrals, 3)
        self.assertEqual(result.source_invite_referrals, 2)
        self.assertEqual(result.invite_referrals_set, 1)
        self.assertEqual(result.cross_sell_referrals_set, 1)
        self.assertEqual(result.invitee_missing, 1)
        self.invitee.refresh_from_db()
        self.assertIsNone(self.invitee.referred_by_id)

    def test_apply_links_by_natural_key_and_is_idempotent(self):
        import_cmp_registration_referrals(self.export, apply=True)
        self.invitee.refresh_from_db()
        self.xsell.refresh_from_db()
        self.assertEqual(self.invitee.referred_by_id, self.inviter.pk)
        self.assertEqual(self.xsell.referred_by_id, self.inviter.pk)

        again = import_cmp_registration_referrals(self.export, apply=True)
        self.assertEqual(again.invite_referrals_set + again.cross_sell_referrals_set, 0)
        self.assertEqual(again.already_set, 2)

    def test_existing_genmedia_referrals_show_up_as_invites(self):
        import_cmp_registration_referrals(self.export, apply=True)
        rows = campaign_inviter_counts(self.genmedia)
        self.assertEqual(
            [(row.registration.pk, row.invited) for row in rows], [(self.inviter.pk, 1)]
        )
        # The cross-sell is not an invite on either campaign.
        self.assertEqual(campaign_inviter_counts(self.llm), [])

    def test_a_referrer_set_on_the_site_is_never_overwritten(self):
        other = CourseRegistration.objects.create(campaign=self.genmedia, email="o@example.com")
        self.invitee.referred_by = other
        self.invitee.save()
        result = import_cmp_registration_referrals(self.export, apply=True)
        self.invitee.refresh_from_db()
        self.assertEqual(self.invitee.referred_by_id, other.pk)
        self.assertEqual(result.already_set_differently, 1)

    def test_an_export_without_referrals_is_refused(self):
        bare = self.directory / "bare.db"
        connection = sqlite3.connect(bare)
        connection.execute("CREATE TABLE courses_courseregistration (id INTEGER PRIMARY KEY)")
        connection.commit()
        connection.close()
        with self.assertRaises(CmpRegistrationReferralImportError):
            import_cmp_registration_referrals(bare)
