from datetime import timedelta
from uuid import uuid4

from allauth.account.models import EmailAddress
from community_base.events.models import EventRegistration, EventReminder
from community_base.jobs.models import JobIntent
from community_base.mail.models import EmailDelivery
from django.contrib.auth.models import Permission
from django.test import TestCase
from django.utils import timezone

from academy.models import AcademySignup
from accounts.models import CmpLearnerClaim, User
from accounts.privacy_capabilities import ERASURE_APPLY, ERASURE_INSPECT, ERASURE_PERMISSION
from core.audit import AuditWriteContext, record_audit_event
from core.models import AuditEvent, PendingNewsletterSignup
from courses.models import (
    CmpHistoryClaim,
    Cohort,
    CourseRegistration,
    Enrollment,
    LearnerProfile,
    RegistrationCampaign,
)
from event_registrants.models import EventRegistrantIdentity
from events.identity import create_event_identity
from management_auth.models import APIPrincipal
from management_auth.services import create_principal, issue_credential_once
from onboarding.models import PendingIntent

EMAIL = "learner@example.test"
PATH = "/api/v1/admin/privacy/erasure"


class PrivacyErasureTests(TestCase):
    def setUp(self):
        self.permission = Permission.objects.get(
            content_type__app_label="accounts", codename="erase_website_records"
        )
        self.token = self.make_operator("privacy-operator", (ERASURE_INSPECT, ERASURE_APPLY))

    def make_operator(self, name, scopes):
        principal = create_principal(
            kind=APIPrincipal.Kind.SERVICE,
            name=name,
            identity_snapshot=f"service:{name}",
            permissions=(self.permission,),
        )
        result = issue_credential_once(
            actor_principal=principal,
            target_principal_id=principal.id,
            name=name,
            scopes=scopes,
            idempotency_key=name,
            actor_permission=ERASURE_PERMISSION,
        )
        return result.response["token"]

    def post(self, operation, payload, *, token=None, key="privacy-test"):
        return self.client.post(
            f"{PATH}/{operation}",
            data=payload,
            content_type="application/json",
            headers={
                "Authorization": f"Bearer {self.token if token is None else token}",
                "Idempotency-Key": key,
            },
        )

    def inspect(self, mode="preview", email=EMAIL):
        response = self.post("inspect", {"mode": mode, "email": email})
        self.assertEqual(response.status_code, 200, response.content)
        self.assertIn("no-store", response.headers["Cache-Control"])
        self.assertNotContains(response, EMAIL)
        return response.json()

    def erase(self, token, **extra):
        return self.post(
            "apply", {"email": EMAIL, "preview_token": token, "confirmed": True, **extra}
        )

    def test_exact_email_erasure_covers_guest_and_account_records(self):
        user = User.objects.create_user(username="synthetic", email=EMAIL)
        other = User.objects.create_user(username="unrelated", email="learner+extra@example.test")
        EmailAddress.objects.create(user=user, email=EMAIL, verified=True, primary=True)
        LearnerProfile.objects.create(user=user, certificate_name="Synthetic Learner")
        retained = record_audit_event(
            action="security.test",
            target_type="security.record",
            outcome=AuditEvent.Outcome.SUCCEEDED,
            context=AuditWriteContext(actor_id=user.pk, actor_ref=f"user:{user.pk}"),
        )
        campaign = RegistrationCampaign.objects.create(slug="test-registration", title="Test")
        registration = CourseRegistration.objects.create(
            campaign=campaign, user=user, email="former-address@example.test"
        )
        referred = CourseRegistration.objects.create(
            campaign=campaign, user=other, email=other.email, referred_by=registration
        )
        now = timezone.now()
        onboarding = PendingIntent.objects.create(
            email=EMAIL,
            email_normalized=EMAIL,
            action="course",
            expires_at=now,
            token_hash="a" * 64,
        )
        academy = AcademySignup.objects.create(
            original_email=EMAIL, normalized_email=EMAIL, kind="waitlist"
        )
        newsletter = PendingNewsletterSignup.objects.create(normalized_email=EMAIL, queued_at=now)
        job = JobIntent.objects.create(
            handler="core.newsletter.subscribe",
            payload={"signup_id": newsletter.pk},
            key_hash="x" * 64,
            payload_hash="y" * 64,
            available_at=now,
        )
        delivery = EmailDelivery.objects.create(
            recipient_email=EMAIL,
            purpose="test",
            idempotency_key="synthetic-delivery",
            job=job,
        )
        event = create_event_identity(
            title="Synthetic Privacy Test Event",
            event_type="webinar",
            description="Synthetic erasure fixture.",
            speakers=[("synthetic-privacy-speaker", "Synthetic Speaker")],
            starts_at=now,
        )
        event_registration = EventRegistration.objects.create(
            event=event, original_email=EMAIL, normalized_email=EMAIL
        )
        EventReminder.objects.create(
            registration=event_registration,
            registration_version=event_registration.version,
            interval="24h",
            scheduled_for=now + timedelta(days=1),
            delivery=delivery,
        )
        EventRegistrantIdentity.objects.create(account=user)
        # CMP import claims: the erased person's mappings go, other people's stay.
        CmpLearnerClaim.objects.create(source_id=101, user_id=user.pk)
        CmpLearnerClaim.objects.create(source_id=102, user_id=other.pk)
        CmpHistoryClaim.objects.create(
            table="courses_courseregistration", source_id=201, target_id=registration.pk
        )
        CmpHistoryClaim.objects.create(
            table="courses_courseregistration", source_id=202, target_id=referred.pk
        )
        CmpHistoryClaim.objects.create(
            table="courses_enrollment", source_id=203, target_id=registration.pk
        )

        preview = self.inspect(email=f"  {EMAIL.upper()}  ")
        for label in (
            "accounts.User",
            "academy.AcademySignup",
            "courses.LearnerProfile",
            "courses.CourseRegistration",
            "events.EventRegistration",
            "events.EventReminder",
            "event_registrants.EventRegistrantIdentity",
            "onboarding.PendingIntent",
            "cb_mail.EmailDelivery",
            "cb_jobs.JobIntent",
            "accounts.CmpLearnerClaim",
            "courses.CmpHistoryClaim",
        ):
            self.assertEqual(preview["counts"][label], 1)
        self.assertFalse(self.inspect("verify")["verified"])
        self.assertTrue(User.objects.filter(pk=user.pk).exists())

        denied = self.erase(preview["preview_token"], confirmed="true")
        self.assertEqual(denied.status_code, 403)
        response = self.erase(preview["preview_token"])
        self.assertEqual(response.status_code, 200, response.content)
        self.assertNotContains(response, EMAIL)
        self.assertEqual(response.json()["deleted_counts"]["accounts.User"], 1)
        self.assertFalse(response.json()["replayed"])
        self.assertTrue(self.erase(preview["preview_token"]).json()["replayed"])
        self.assertEqual(
            self.erase(preview["preview_token"], email=other.email).json()["error"]["code"],
            "idempotency_conflict",
        )
        self.assertEqual(
            AuditEvent.objects.filter(action=ERASURE_APPLY, outcome="succeeded").count(), 1
        )
        self.assertEqual(
            self.inspect("verify"), {"scope": "website_database", "counts": {}, "verified": True}
        )
        for row in (user, onboarding, academy, newsletter, job, delivery, event_registration):
            self.assertFalse(type(row).objects.filter(pk=row.pk).exists())
        self.assertTrue(User.objects.filter(pk=other.pk).exists())
        self.assertEqual(list(CmpLearnerClaim.objects.values_list("source_id", flat=True)), [102])
        self.assertEqual(
            sorted(CmpHistoryClaim.objects.values_list("source_id", flat=True)), [202, 203]
        )
        referred.refresh_from_db()
        self.assertIsNone(referred.referred_by_id)
        retained.refresh_from_db()
        self.assertIsNone(retained.actor_id)
        self.assertEqual(retained.actor_ref, f"user:{user.pk}")

    def test_scope_and_current_permission_are_required(self):
        inspect_token = self.make_operator("inspect-only", (ERASURE_INSPECT,))
        preview = self.inspect()
        payload = {"email": EMAIL, "preview_token": preview["preview_token"], "confirmed": True}
        self.assertEqual(self.post("apply", payload, token="").status_code, 401)
        self.assertEqual(self.post("apply", payload, token=inspect_token).status_code, 403)
        self.assertEqual(
            self.post(
                "apply", payload, token=self.make_operator("different-operator", (ERASURE_APPLY,))
            ).json()["error"]["code"],
            "stale_preview",
        )
        APIPrincipal.objects.get(name="privacy-operator").permissions.clear()
        self.assertEqual(self.post("apply", payload).status_code, 403)

    def test_stale_preview_and_ownership_conflicts_fail_closed(self):
        token = self.inspect()["preview_token"]
        User.objects.create_user(username="target", email=EMAIL)
        self.assertEqual(self.erase(token).json()["error"]["code"], "stale_preview")
        self.assertEqual(self.erase(token + "bad").json()["error"]["code"], "invalid_preview")
        other = User.objects.create_user(username="other", email="other@example.test")
        EmailAddress.objects.create(user=other, email=EMAIL, verified=False)
        response = self.post("inspect", {"mode": "preview", "email": EMAIL})
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["error"]["code"], "ownership_conflict")
        self.assertNotContains(response, EMAIL, status_code=409)
        self.assertEqual(
            self.post("inspect", {"mode": "preview", "email": [EMAIL]}).status_code, 400
        )

    def test_running_delivery_blocks_the_whole_transaction(self):
        user = User.objects.create_user(username="waiting", email=EMAIL)
        now = timezone.now()
        delivery = EmailDelivery.objects.create(
            recipient_email=EMAIL, purpose="test", idempotency_key="running-delivery"
        )
        job = JobIntent.objects.create(
            handler="cb_mail.deliver",
            payload={"delivery_id": str(delivery.pk)},
            key_hash="x" * 64,
            payload_hash="y" * 64,
            status=JobIntent.Status.RUNNING,
            available_at=now,
            lease_token=uuid4(),
            lease_expires_at=now + timedelta(minutes=5),
        )
        token = self.inspect()["preview_token"]
        response = self.erase(token)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["error"]["code"], "delivery_in_progress")
        self.assertTrue(User.objects.filter(pk=user.pk).exists())
        self.assertTrue(EmailDelivery.objects.filter(pk=delivery.pk).exists())
        JobIntent.objects.filter(pk=job.pk).update(
            status=JobIntent.Status.SUCCEEDED, lease_token=None, lease_expires_at=None
        )
        self.assertEqual(self.erase(token).status_code, 200)

    def test_staff_account_requires_review(self):
        User.objects.create_user(username="staff", email=EMAIL, is_staff=True)
        response = self.post("inspect", {"mode": "preview", "email": EMAIL})
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["error"]["code"], "protected_account")

    def test_existing_certificate_files_require_handling_before_erasure(self):
        user = User.objects.create_user(username="graduate", email=EMAIL)
        cohort = Cohort.objects.create(slug="synthetic-erasure-cohort", title="Synthetic Cohort")
        enrollment = Enrollment.objects.create(
            student=user, course=cohort, certificate_url="https://example.test/certificate.pdf"
        )
        preview = self.inspect()
        self.assertEqual(preview["certificate_references"], 1)
        self.assertEqual(
            self.erase(preview["preview_token"]).json()["error"]["code"],
            "certificate_storage_pending",
        )
        self.assertTrue(Enrollment.objects.filter(pk=enrollment.pk).exists())
        self.assertEqual(
            self.erase(preview["preview_token"], certificates_handled=True).status_code, 200
        )
