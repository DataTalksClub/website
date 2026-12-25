import csv
import io
import json

from django.test import Client

from core.models import AuditEvent
from courses.models import Cohort, CourseRegistration, RegistrationCampaign

from .registration_campaign_base import RegistrationCampaignAPITestBase


class RegistrationCampaignAPITestCase(RegistrationCampaignAPITestBase):
    def test_create_and_patch_registration_campaign(self):
        create_payload = {
            "slug": "llm-zoomcamp",
            "title": "LLM Zoomcamp",
            "edition_label": "2026 cohort",
            "current_course": self.course.slug,
            "marketing_markdown": "Register now",
        }
        response = self.post_campaign(self.client, create_payload)

        self.assertEqual(response.status_code, 201)
        data = response.json()
        self.assertEqual(data["slug"], "llm-zoomcamp")
        self.assertEqual(data["current_course"], self.course.slug)

        patch_payload = {
            "current_course": None,
        }
        response = self.patch_campaign(self.client, patch_payload)

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertIsNone(data["current_course"])

    def test_create_with_current_course_goes_through_open_new_cohort_and_is_audited(self):
        create_payload = {
            "slug": "llm-zoomcamp",
            "title": "LLM Zoomcamp",
            "current_course": self.course.slug,
        }
        response = self.post_campaign(self.client, create_payload)

        self.assertEqual(response.status_code, 201)
        event = AuditEvent.objects.get(
            action="courses.registration_campaign.cohort_opened"
        )
        self.assertEqual(event.target_label, "llm-zoomcamp")
        self.assertEqual(
            event.changes["current_course_id"],
            {"before": None, "after": self.course.pk},
        )

    def test_patch_current_course_null_goes_through_stop_registration_and_is_audited(self):
        campaign = self.create_campaign()

        response = self.patch_campaign(self.client, {"current_course": None})

        self.assertEqual(response.status_code, 200)
        event = AuditEvent.objects.get(
            action="courses.registration_campaign.registration_stopped"
        )
        self.assertEqual(event.target_label, campaign.slug)
        self.assertEqual(
            event.changes["current_course_id"],
            {"before": self.course.pk, "after": None},
        )

    def test_patch_current_course_to_new_cohort_goes_through_open_new_cohort(self):
        campaign = self.create_campaign()
        campaign.current_course = None
        campaign.save(update_fields=("current_course", "updated_at"))
        next_cohort = Cohort.objects.create(
            slug="llm-zoomcamp-2027",
            title="LLM Zoomcamp 2027",
            description="Next edition",
        )

        response = self.patch_campaign(
            self.client, {"current_course": next_cohort.slug}
        )

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["current_course"], next_cohort.slug)
        event = AuditEvent.objects.get(
            action="courses.registration_campaign.cohort_opened"
        )
        self.assertEqual(
            event.changes["current_course_id"],
            {"before": None, "after": next_cohort.pk},
        )

    def test_patch_cannot_repoint_an_open_campaign_directly_to_another_cohort(self):
        self.create_campaign()
        other_cohort = Cohort.objects.create(
            slug="llm-zoomcamp-2027",
            title="LLM Zoomcamp 2027",
            description="Next edition",
        )

        response = self.patch_campaign(
            self.client, {"current_course": other_cohort.slug}
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.json()["code"], "invalid_registration_campaign_state"
        )
        campaign = RegistrationCampaign.objects.get(slug="llm-zoomcamp")
        self.assertEqual(campaign.current_course, self.course)
        self.assertEqual(
            AuditEvent.objects.filter(
                action="courses.registration_campaign.cohort_opened"
            ).count(),
            0,
        )

    def test_patch_current_course_to_its_own_value_is_a_no_op(self):
        campaign = self.create_campaign()

        response = self.patch_campaign(
            self.client, {"current_course": self.course.slug}
        )

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["current_course"], self.course.slug)
        campaign.refresh_from_db()
        self.assertEqual(campaign.current_course, self.course)
        self.assertFalse(
            AuditEvent.objects.filter(
                action__startswith="courses.registration_campaign."
            ).exists()
        )

    def test_patch_current_course_null_on_already_stopped_campaign_is_a_no_op(self):
        campaign = self.create_campaign()
        campaign.current_course = None
        campaign.save(update_fields=("current_course", "updated_at"))

        # CMP's PATCH is an upsert-style resync, so repeating "already stopped" must
        # succeed silently rather than fail closed -- only a genuine state transition
        # goes through the guarded stop_registration/open_new_cohort services.
        response = self.patch_campaign(self.client, {"current_course": None})

        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.json()["current_course"])
        self.assertFalse(
            AuditEvent.objects.filter(
                action__startswith="courses.registration_campaign."
            ).exists()
        )

    def test_registration_campaign_registrations_stats(self):
        campaign = self.create_campaign()
        registration = self.create_registration(campaign)
        registration.role = CourseRegistration.Role.DATA_ENGINEER
        registration.save()

        url = self.campaign_registrations_url()
        response = self.client.get(url)

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["stats"]["total"], 1)
        self.assertEqual(data["stats"]["by_region"][0]["value"], "Europe")
        self.assertEqual(
            data["registrations"][0]["email"],
            "student@example.com",
        )
        self.assertEqual(
            data["registrations"][0]["company_name"],
            "Acme Data",
        )

    def test_registrations_export_reports_the_nebius_email_sharing_choice(self):
        campaign = self.create_campaign()
        registration = self.create_registration(campaign)
        self.assertFalse(registration.accepted_nebius_sharing)

        before = self.client.get(self.campaign_registrations_url()).json()
        registration.accepted_nebius_sharing = True
        registration.save(update_fields=["accepted_nebius_sharing"])
        after = self.client.get(self.campaign_registrations_url()).json()

        self.assertIs(before["registrations"][0]["accepted_nebius_sharing"], False)
        self.assertIs(after["registrations"][0]["accepted_nebius_sharing"], True)

    def test_move_registrations_to_waitlist(self):
        campaign = self.create_campaign()
        reg1 = CourseRegistration.objects.create(
            campaign=campaign,
            course=self.course,
            email="one@example.com",
            name="One",
            country="Germany",
            region="Europe",
            accepted_newsletter=True,
        )
        reg2 = CourseRegistration.objects.create(
            campaign=campaign,
            course=self.course,
            email="two@example.com",
            name="Two",
            country="Germany",
            region="Europe",
            accepted_newsletter=True,
        )
        url = f"/api/registration-campaigns/{campaign.slug}/registrations/move-to-waitlist/"

        # Fails closed while campaign still promotes an active cohort
        active_resp = self.client.post(url, data=json.dumps({}), content_type="application/json")
        self.assertEqual(active_resp.status_code, 400)
        self.assertEqual(active_resp.json()["code"], "campaign_has_active_cohort")

        # Stop registration (current_course -> None)
        self.patch_campaign(self.client, {"current_course": None})

        # Dry run counts without mutating
        dry_resp = self.client.post(
            url,
            data=json.dumps({"from_cohort": self.course.slug, "dry_run": True}),
            content_type="application/json",
        )
        self.assertEqual(dry_resp.status_code, 200, dry_resp.content)
        self.assertEqual(dry_resp.json()["matched"], 2)
        self.assertEqual(dry_resp.json()["moved"], 0)
        reg1.refresh_from_db()
        self.assertEqual(reg1.course_id, self.course.id)

        # Move only one@example.com
        resp = self.client.post(
            url,
            data=json.dumps({"from_cohort": self.course.slug, "emails": ["ONE@example.com"]}),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(resp.json()["moved"], 1)
        reg1.refresh_from_db()
        reg2.refresh_from_db()
        self.assertIsNone(reg1.course_id)
        self.assertTrue(reg1.rollover)
        self.assertEqual(reg2.course_id, self.course.id)


class RegistrationExportTests(RegistrationCampaignAPITestBase):
    def test_registration_export_fixed_header_status_and_complete_campaign(self):
        campaign = self.create_campaign()
        registration = self.create_registration(campaign)
        registration.name = "=1+1"
        registration.role = CourseRegistration.Role.DATA_ENGINEER
        registration.status = CourseRegistration.Status.APPROVED
        registration.accepted_nebius_sharing = True
        registration.save()
        CourseRegistration.objects.bulk_create(
            CourseRegistration(
                campaign=campaign,
                email=f"fixture-{i}@example.test",
                email_normalized=f"fixture-{i}@example.test",
            )
            for i in range(500)
        )
        url = self.campaign_registrations_url()
        params = {"view": "export", "confirmed": "true"}
        response = self.client.get(url, params | {"format": "csv", "limit": 1})
        self.assertIn("no-store", response.headers["Cache-Control"])
        self.assertIn("private", response.headers["Cache-Control"])
        rows = list(csv.reader(io.StringIO(response.json()["content"])))
        header = "id,email,name,company,country,region,role,status,created_at,consent".split(",")
        self.assertEqual(rows[0], header)
        self.assertEqual(len(rows), 502)
        self.assertEqual(
            rows[1],
            [
                str(registration.pk),
                "student@example.com",
                "'=1+1",
                "Acme Data",
                "Germany",
                "Europe",
                "data_engineer",
                "approved",
                registration.created_at.isoformat(),
                "True",
            ],
        )
        data = self.client.get(url, params | {"consented_only": "true"}).json()
        self.assertEqual(data["count"], 1)
        [row] = json.loads(data["content"])
        self.assertEqual(list(row), header)
        self.assertIs(row["consent"], True)
        self.assertEqual(row["status"], "approved")

        counts = self.client.get(url, {"view": "export-counts"}).json()
        self.assertEqual(
            counts,
            {
                "total": 501,
                "consented": 1,
                "by_status": {"approved": 1, "pending": 500, "rejected": 0},
            },
        )
        self.assertEqual(self.client.get(url, {"view": "export"}).status_code, 400)
        self.assertIn(Client().get(url, params).status_code, (401, 403))
        audits = AuditEvent.objects.filter(action="courses.registration_campaign.exported")
        self.assertEqual(audits.count(), 2)
        self.assertEqual(
            audits.get(metadata__consented_only=True).metadata,
            {"count": 1, "consented_only": True, "partner_ready": False},
        )

    def test_registration_export_partner_ready_requires_consent_and_only_contains_email(self):
        campaign = self.create_campaign()
        registration = self.create_registration(campaign)
        registration.accepted_nebius_sharing = True
        registration.save()
        url = self.campaign_registrations_url()
        params = {
            "view": "export",
            "confirmed": "true",
            "partner_ready": "true",
            "consented_only": "false",
        }
        self.assertEqual(self.client.get(url, params).status_code, 400)
        params["consented_only"] = "true"
        [row] = json.loads(self.client.get(url, params).json()["content"])
        self.assertEqual(
            {key: value for key, value in row.items() if value is not None},
            {"email": "student@example.com", "consent": True},
        )
