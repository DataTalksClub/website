"""Deduped registration headcounts: one person in many cohorts counts once."""

from __future__ import annotations

import io
import json
from typing import Any

from django.core.management import call_command
from django.test import TestCase

from courses.models.cohort import CourseRegistration, RegistrationCampaign
from courses.services.registration_totals_admin import course_registration_totals
from test_support.course_catalog import make_cohort, make_family


def _registration(
    campaign: RegistrationCampaign,
    email: str,
    *,
    cohort=None,
    status: str = CourseRegistration.Status.APPROVED,
    confirmed: bool = True,
) -> CourseRegistration:
    return CourseRegistration.objects.create(
        campaign=campaign,
        course=cohort,
        email=email,
        name="Synthetic learner",
        country="Germany",
        region="Europe",
        role=CourseRegistration.Role.DATA_ENGINEER,
        status=status,
        email_confirmed=confirmed,
    )


class RegistrationUniqueCountsTests(TestCase):
    family: Any
    cohort_2026: Any
    cohort_2027: Any
    other_cohort: Any
    campaign: RegistrationCampaign
    historical_campaign: RegistrationCampaign
    other_campaign: RegistrationCampaign
    waiting_campaign: RegistrationCampaign

    @classmethod
    def setUpTestData(cls) -> None:
        cls.family = make_family("de-zoomcamp", "DE Zoomcamp")
        cls.cohort_2026 = make_cohort(cls.family, 2026)
        cls.cohort_2027 = make_cohort(cls.family, 2027)
        other_family = make_family("ml-zoomcamp", "ML Zoomcamp")
        cls.other_cohort = make_cohort(other_family, 2026)
        cls.campaign = RegistrationCampaign.objects.create(
            slug="de-zoomcamp", title="DE Zoomcamp", current_course=cls.cohort_2027
        )
        cls.historical_campaign = RegistrationCampaign.objects.create(
            slug="historical-de-zoomcamp-2026",
            title="DE Zoomcamp 2026 (Historical)",
        )
        cls.other_campaign = RegistrationCampaign.objects.create(
            slug="ml-zoomcamp", title="ML Zoomcamp", current_course=cls.other_cohort
        )
        cls.waiting_campaign = RegistrationCampaign.objects.create(
            slug="waiting-course", title="Waiting"
        )
        # One person in two DE cohorts under different campaigns (case
        # differs; the model normalizes), plus a second DE-only person.
        _registration(cls.campaign, "Repeat@Example.com", cohort=cls.cohort_2027)
        _registration(cls.historical_campaign, "repeat@example.com", cohort=cls.cohort_2026)
        _registration(cls.campaign, "de-only@example.com", cohort=cls.cohort_2027)
        # The same repeat person in another family, and a waiting-list row
        # on a campaign promoting no cohort (it keeps course NULL).
        _registration(cls.other_campaign, "REPEAT@example.com", cohort=cls.other_cohort)
        _registration(cls.waiting_campaign, "waiting@example.com")

    def test_global_unique_counts_dedupe_across_cohorts_and_case(self) -> None:
        body = course_registration_totals({})
        self.assertEqual(body["totals"]["rows"], 5)
        # repeat x3 (two DE cohorts + ML) + de-only + waiting = 3 people.
        self.assertEqual(body["totals"]["unique_emails"], 3)
        self.assertEqual(body["totals"]["unique_emails_excluding_null_cohort"], 2)

    def test_cohort_and_family_unique_counts(self) -> None:
        body = course_registration_totals({})
        by_slug = {row["cohort_slug"]: row for row in body["cohorts"] if row["cohort_slug"]}
        self.assertEqual(by_slug["de-zoomcamp-2027"]["rows"], 2)
        self.assertEqual(by_slug["de-zoomcamp-2027"]["unique_emails"], 2)
        self.assertEqual(by_slug["de-zoomcamp-2026"]["unique_emails"], 1)
        self.assertEqual(by_slug["ml-zoomcamp-2026"]["unique_emails"], 1)
        by_family = {row["family_slug"]: row for row in body["families"]}
        # Repeat is in two DE cohorts: 3 rows, 2 people for the family.
        self.assertEqual(by_family["de-zoomcamp"]["rows"], 3)
        self.assertEqual(by_family["de-zoomcamp"]["unique_emails"], 2)
        self.assertEqual(by_family["ml-zoomcamp"]["rows"], 1)
        self.assertEqual(by_family["ml-zoomcamp"]["unique_emails"], 1)

    def test_null_cohort_carries_unique_emails(self) -> None:
        body = course_registration_totals({})
        assert body["null_cohort"] is not None
        self.assertEqual(body["null_cohort"]["rows"], 1)
        self.assertEqual(body["null_cohort"]["unique_emails"], 1)

    def test_family_filter_scopes_uniques(self) -> None:
        body = course_registration_totals({"family": "de-zoomcamp"})
        self.assertEqual(body["family"], "de-zoomcamp")
        self.assertEqual(body["totals"]["rows"], 3)
        self.assertEqual(body["totals"]["unique_emails"], 2)
        self.assertEqual([row["family_slug"] for row in body["families"]], ["de-zoomcamp"])
        self.assertIsNone(body["null_cohort"])

    def test_command_reports_counts_and_no_identities(self) -> None:
        out = io.StringIO()
        call_command("course_registration_unique_counts", stdout=out)
        report = json.loads(out.getvalue())
        self.assertIn("counted_at_utc", report)
        self.assertEqual(report["totals"]["rows"], 5)
        self.assertEqual(report["totals"]["unique_emails"], 3)
        # Aggregate counts only: no address ever reaches the output.
        self.assertNotIn("repeat@example.com", out.getvalue())
        self.assertNotIn("waiting@example.com", out.getvalue())
