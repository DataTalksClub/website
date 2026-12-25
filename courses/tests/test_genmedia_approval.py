import json
from datetime import datetime
from io import StringIO
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

from community_base.jobs.models import JobIntent
from community_base.jobs.registry import registered_schedules
from community_base.mail.backends.ses_local import render_delivery
from django.core.management import call_command
from django.test import override_settings
from django.urls import reverse

from accounts.models import User
from core.tests import test_bootstrap_context
from courses import genmedia_approval
from courses.genmedia_approval import AUTO_APPROVAL_SCHEDULE, decide_pending_registrations
from courses.genmedia_policy import (
    AUTO_APPROVAL_LIMIT,
    CAMPAIGN_SLUG,
    DECISION_COHORT_SLUG,
    EXCLUDED_UKRAINE_REGIONS,
    RESTRICTED_COUNTRIES,
    RESTRICTED_ENTRIES,
    excluded_reason,
)
from courses.models import Cohort, CourseRegistration
from courses.tests.registration_campaign_base import RegistrationCampaignBase
from courses.tests.test_application_notifications import (
    approved_deliveries,
    rejected_deliveries,
)


class GenmediaPolicyTests(RegistrationCampaignBase):
    def test_restricted_configuration_has_exact_nineteen_entries(self):
        self.assertEqual(
            RESTRICTED_ENTRIES,
            (
                "Belarus",
                "Benin",
                "Bolivia",
                "Cameroon",
                "China",
                "Costa Rica",
                "Crimea (Ukraine)",
                "Cuba",
                "DPR / LPR (Ukraine)",
                "Georgia",
                "Hong Kong",
                "Indonesia",
                "Iran",
                "Kyrgyzstan",
                "Moldova",
                "Nigeria",
                "North Korea",
                "Pakistan",
                "Russia",
            ),
        )
        self.assertEqual(len(RESTRICTED_ENTRIES), 19)
        self.assertNotIn("Ukraine", RESTRICTED_COUNTRIES)
        self.assertEqual(AUTO_APPROVAL_LIMIT, 2000)

    def test_region_policy_excludes_only_crimea_and_occupied_east(self):
        self.assertEqual(
            EXCLUDED_UKRAINE_REGIONS,
            {"crimea", "donetsk_occupied", "luhansk_occupied"},
        )
        self.assertEqual(
            excluded_reason(SimpleNamespace(country="Ukraine", ukraine_region="")),
            "",
        )
        self.assertEqual(
            excluded_reason(SimpleNamespace(country="Ukraine", ukraine_region="donetsk_occupied")),
            "Ukraine region",
        )
        self.assertEqual(
            excluded_reason(SimpleNamespace(country="Russia", ukraine_region="")),
            "country",
        )


@override_settings(
    REGISTRATION_REQUIRES_ACCOUNT=False,
    PUBLIC_BASE_URL="https://courses.example.com",
    GENMEDIA_NIGHTLY_DECISIONS_ENABLED=True,
)
class GenmediaNightlyApprovalTests(RegistrationCampaignBase):
    def setUp(self):
        super().setUp()
        self.campaign.slug = CAMPAIGN_SLUG
        self.campaign.requires_approval = True
        self.campaign.save(update_fields=["slug", "requires_approval"])
        self.course.slug = DECISION_COHORT_SLUG
        self.course.save(update_fields=["slug"])

    def registration(self, *, email, country, ukraine_region=""):
        return CourseRegistration.objects.create(
            campaign=self.campaign,
            course=self.course,
            email=email,
            name="Test Applicant",
            country=country,
            region="",
            ukraine_region=ukraine_region,
            role=CourseRegistration.Role.ML_ENGINEER,
            status=CourseRegistration.Status.PENDING,
        )

    BERLIN_EVENING = datetime(2026, 11, 3, 20, tzinfo=ZoneInfo("Europe/Berlin"))

    def test_nightly_decisions_approve_eligible_and_reject_restricted_through_review(self):
        eligible = self.registration(
            email="eligible@example.test", country="Ukraine", ukraine_region="lviv"
        )
        excluded_country = self.registration(email="country@example.test", country="Belarus")
        excluded_region = self.registration(
            email="region@example.test", country="Ukraine", ukraine_region="crimea"
        )

        result = decide_pending_registrations(now=self.BERLIN_EVENING)

        self.assertEqual(
            (result["approved"], result["rejected"], result["excluded"], result["failed"]),
            (1, 2, 2, 0),
        )
        eligible.refresh_from_db()
        excluded_country.refresh_from_db()
        excluded_region.refresh_from_db()
        self.assertEqual(eligible.status, CourseRegistration.Status.APPROVED)
        self.assertIsNotNone(eligible.auto_approved_at)
        self.assertEqual(excluded_country.status, CourseRegistration.Status.REJECTED)
        self.assertEqual(excluded_region.status, CourseRegistration.Status.REJECTED)
        self.assertIsNone(excluded_country.auto_approved_at)
        self.assertEqual(
            list(
                CourseRegistration.objects.filter(auto_approved_at__isnull=False).values_list(
                    "email", flat=True
                )
            ),
            ["eligible@example.test"],
        )
        # The standard review path: one decision email per applicant.
        self.assertEqual(
            sorted(approved_deliveries().values_list("idempotency_key", flat=True)),
            [f"application-approved:{eligible.pk}"],
        )
        self.assertEqual(
            sorted(rejected_deliveries().values_list("idempotency_key", flat=True)),
            sorted(
                f"application-rejected:{pk}" for pk in (excluded_country.pk, excluded_region.pk)
            ),
        )

    def test_a_repeated_run_decides_and_sends_nothing_twice(self):
        eligible = self.registration(email="eligible@example.test", country="Germany")
        self.registration(email="country@example.test", country="Pakistan")
        decide_pending_registrations(now=self.BERLIN_EVENING)
        eligible.refresh_from_db()
        first_approved_at = eligible.auto_approved_at
        mail_before = JobIntent.objects.filter(handler="cb_mail.deliver").count()
        deliveries_before = approved_deliveries().count() + rejected_deliveries().count()

        again = decide_pending_registrations(now=self.BERLIN_EVENING)

        self.assertEqual((again["approved"], again["rejected"]), (0, 0))
        self.assertEqual(JobIntent.objects.filter(handler="cb_mail.deliver").count(), mail_before)
        self.assertEqual(
            approved_deliveries().count() + rejected_deliveries().count(), deliveries_before
        )
        eligible.refresh_from_db()
        self.assertEqual(eligible.auto_approved_at, first_approved_at)

    def test_pending_decisions_target_the_named_cohort_after_registration_closes(self):
        eligible = self.registration(email="eligible@example.test", country="Germany")
        unbound = self.registration(email="next@example.test", country="Germany")
        unrelated = self.registration(email="other@example.test", country="Germany")
        next_cohort = Cohort.objects.create(slug="genmedia-next", title="GenMedia Next")
        CourseRegistration.objects.filter(pk=unbound.pk).update(course=None)
        CourseRegistration.objects.filter(pk=unrelated.pk).update(course=next_cohort)
        self.campaign.current_course = None
        self.campaign.save(update_fields=["current_course"])

        result = decide_pending_registrations(now=self.BERLIN_EVENING)
        self.assertEqual((result["approved"], result["failed"]), (1, 0))
        eligible.refresh_from_db()
        self.assertEqual(eligible.status, CourseRegistration.Status.APPROVED)
        self.assertEqual(
            approved_deliveries().get().idempotency_key, f"application-approved:{eligible.pk}"
        )
        for registration in (unbound, unrelated):
            registration.refresh_from_db()
            self.assertEqual(registration.status, CourseRegistration.Status.PENDING)

    @override_settings(GENMEDIA_NIGHTLY_DECISIONS_ENABLED=False)
    def test_read_only_plan_lists_decisions_while_scheduled_notifications_are_held(self):
        eligible = self.registration(email="eligible@example.test", country="Germany")
        restricted = self.registration(email="restricted@example.test", country="Iran")
        self.campaign.current_course = None
        self.campaign.save(update_fields=["current_course"])

        output = StringIO()
        call_command("plan_genmedia_decisions", stdout=output)
        plan = json.loads(output.getvalue())
        self.assertEqual(plan["pending_count"], 2)
        self.assertFalse(plan["scheduled_decisions_enabled"])
        self.assertEqual(
            [
                (row["registration_id"], row["decision"], row["mail_purpose"])
                for row in plan["entries"]
            ],
            [
                (eligible.pk, "approved", "application-approved"),
                (restricted.pk, "rejected", "application-rejected"),
            ],
        )
        self.assertNotIn("@example.test", output.getvalue())
        self.assertEqual(decide_pending_registrations(now=self.BERLIN_EVENING)["held"], 2)
        for registration in (eligible, restricted):
            registration.refresh_from_db()
            self.assertEqual(registration.status, CourseRegistration.Status.PENDING)
        self.assertFalse(approved_deliveries().exists())
        self.assertFalse(rejected_deliveries().exists())

    def test_a_row_decided_by_an_overlapping_run_is_left_alone(self):
        row = self.registration(email="eligible@example.test", country="Germany")
        original = genmedia_approval._decide

        def decided_meanwhile(pk, decision, decided_at):
            # Another run (or an operator) decides the row after this run
            # listed it as pending and before it takes the row lock.
            CourseRegistration.objects.filter(pk=pk).update(
                status=CourseRegistration.Status.REJECTED
            )
            return original(pk, decision, decided_at)

        with patch("courses.genmedia_approval._decide", side_effect=decided_meanwhile):
            result = decide_pending_registrations(now=self.BERLIN_EVENING)

        self.assertEqual(result["approved"], 0)
        row.refresh_from_db()
        self.assertEqual(row.status, CourseRegistration.Status.REJECTED)
        self.assertIsNone(row.auto_approved_at)
        self.assertEqual(approved_deliveries().count(), 0)

    def test_non_approval_utc_window_does_not_touch_pending_rows(self):
        pending = self.registration(email="pending@example.test", country="Germany")
        restricted = self.registration(email="restricted@example.test", country="Russia")
        before_window = datetime(2026, 11, 3, 19, tzinfo=ZoneInfo("Europe/Berlin"))

        result = decide_pending_registrations(now=before_window)

        self.assertEqual((result["approved"], result["rejected"]), (0, 0))
        pending.refresh_from_db()
        restricted.refresh_from_db()
        self.assertEqual(pending.status, CourseRegistration.Status.PENDING)
        self.assertEqual(restricted.status, CourseRegistration.Status.PENDING)

    def test_cap_issues_a_capacity_decision_and_preserves_restricted_rejection(self):
        pending = self.registration(email="pending@example.test", country="Germany")
        restricted = self.registration(email="restricted@example.test", country="Iran")

        with patch("courses.genmedia_approval.AUTO_APPROVAL_LIMIT", 2):
            result = decide_pending_registrations(now=self.BERLIN_EVENING)
            decide_pending_registrations(now=self.BERLIN_EVENING)

        self.assertTrue(result["stopped_at_limit"])
        self.assertEqual((result["approved"], result["rejected"], result["cohort_full"]), (0, 1, 1))
        pending.refresh_from_db()
        restricted.refresh_from_db()
        self.assertEqual(pending.status, CourseRegistration.Status.REJECTED)
        self.assertIsNone(pending.auto_approved_at)
        self.assertEqual(restricted.status, CourseRegistration.Status.REJECTED)
        self.assertFalse(approved_deliveries().exists())
        self.assertEqual(rejected_deliveries().count(), 2)
        for row, expected in ((pending, True), (restricted, False)):
            delivery = rejected_deliveries().get(idempotency_key=f"application-rejected:{row.pk}")
            self.assertEqual(
                "This cohort is full" in render_delivery(delivery, delivery.context_data).body_html,
                expected,
            )

    def test_production_worker_fires_the_nightly_decisions(self):
        definition = {item.name: item for item in registered_schedules()}[AUTO_APPROVAL_SCHEDULE]
        self.assertEqual(definition.cron, "0 18,19 * * *")
        result = test_bootstrap_context.BootstrapParserTests().import_deployed_settings(
            "production",
            command=(
                "from website.settings import worker; "
                f"assert {AUTO_APPROVAL_SCHEDULE!r} in worker.WORKER_LOCAL_SCHEDULES"
            ),
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_latest_preview_is_staff_only_and_downloadable_as_csv(self):
        approved = self.registration(email="approved@example.test", country="Germany")
        approved.status = CourseRegistration.Status.APPROVED
        approved.auto_approved_at = datetime(2026, 11, 3, 19, tzinfo=ZoneInfo("UTC"))
        approved.save(update_fields=["status", "auto_approved_at"])
        staff = User.objects.create_superuser(
            username="preview-admin", email="admin@example.test", password="test-password"
        )
        url = reverse("admin:genmedia_approval_preview")
        self.assertEqual(self.client.get(url).status_code, 302)
        self.client.force_login(staff)

        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "approved@example.test")
        csv_response = self.client.get(url, {"format": "csv"})
        self.assertEqual(csv_response.status_code, 200)
        self.assertIn("approved@example.test", csv_response.content.decode("utf-8"))
        changelist = self.client.get(reverse("admin:courses_courseregistration_changelist"))
        self.assertContains(changelist, "Preview latest nightly approvals")
