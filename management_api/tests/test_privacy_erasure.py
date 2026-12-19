import json
from datetime import timedelta
from uuid import uuid4

from allauth.account.models import EmailAddress
from community_base.events.models import EventRegistration, EventReminder
from community_base.jobs.models import JobIntent
from community_base.mail.models import EmailDelivery
from django.apps import apps
from django.contrib.auth.models import Permission
from django.db.models import F
from django.test import TestCase
from django.utils import timezone

from academy.models import AcademySignup
from accounts.models import CmpLearnerClaim, User
from accounts.privacy_capabilities import (
    ERASURE_APPLY,
    ERASURE_EXPORT,
    ERASURE_INSPECT,
    ERASURE_PERMISSION,
)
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


class PrivacyOperatorCase(TestCase):
    def setUp(self):
        self.permission = Permission.objects.get(
            content_type__app_label="accounts", codename="erase_website_records"
        )
        self.token = self.make_operator(
            "privacy-operator", (ERASURE_INSPECT, ERASURE_EXPORT, ERASURE_APPLY)
        )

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

    def export(self, email=EMAIL):
        response = self.post("export", {"email": email})
        self.assertEqual(response.status_code, 200, response.content)
        self.assertIn("no-store", response.headers["Cache-Control"])
        return response.json()

    def erase(self, token, export_token=None, **extra):
        return self.post(
            "apply",
            {
                "email": EMAIL,
                "preview_token": token,
                "export_token": export_token or self.export()["export_token"],
                "confirmed": True,
                **extra,
            },
        )


class PrivacyErasureTests(PrivacyOperatorCase):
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
        exported = self.export()["export_token"]
        response = self.erase(preview["preview_token"], exported)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertNotContains(response, EMAIL)
        self.assertEqual(response.json()["deleted_counts"]["accounts.User"], 1)
        self.assertFalse(response.json()["replayed"])
        self.assertTrue(self.erase(preview["preview_token"], exported).json()["replayed"])
        self.assertEqual(
            self.erase(preview["preview_token"], exported, email=other.email).json()["error"][
                "code"
            ],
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
        payload = {
            "email": EMAIL,
            "preview_token": preview["preview_token"],
            "export_token": self.export()["export_token"],
            "confirmed": True,
        }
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


class PrivacyExportTests(PrivacyOperatorCase):
    """Synthetic fixtures only. Inherits the operator and request helpers."""

    def test_export_returns_only_approved_fields_and_reports_the_rest(self):
        user = User.objects.create_user(
            username="synthetic", email=EMAIL, first_name="Synthetic", password="Secret-pw-1"
        )
        EmailAddress.objects.create(user=user, email=EMAIL, verified=True, primary=True)
        # A verified alias on another address links to the same account.
        EmailAddress.objects.create(
            user=user, email="alias@example.test", verified=True, primary=False
        )
        now = timezone.now()
        PendingIntent.objects.create(
            email=EMAIL,
            email_normalized=EMAIL,
            action="course",
            answers={"note": "write to stranger@example.test and " + EMAIL},
            expires_at=now,
            token_hash="a" * 64,
        )
        AcademySignup.objects.create(
            original_email=EMAIL,
            normalized_email=EMAIL,
            kind="waitlist",
            confirmation_token_digest="d" * 64,
        )
        EmailDelivery.objects.create(
            recipient_email=EMAIL,
            purpose="test",
            idempotency_key="synthetic-delivery",
            context_data={"body": "private third party text"},
        )
        result = self.export()

        self.assertEqual(result["scope"], "website_database")
        users = result["records"]["accounts.User"]
        self.assertEqual(len(users), 1)
        self.assertEqual(users[0]["first_name"], "Synthetic")
        self.assertNotIn("password", users[0])
        # Guest records and the account's alias are both found.
        self.assertEqual(result["counts"]["account.EmailAddress"], 2)
        self.assertEqual(result["counts"]["academy.AcademySignup"], 1)
        text = json.dumps(result)
        for secret in ("Secret-pw-1", "a" * 64, "d" * 64, "private third party text"):
            self.assertNotIn(secret, text)
        answers = result["records"]["onboarding.PendingIntent"][0]["answers"]["note"]
        self.assertNotIn("stranger@example.test", answers)
        self.assertIn(EMAIL, answers)
        self.assertEqual(result["redactions"]["other_addresses_in_text"], 1)
        excluded = {row["source"]: row for row in result["exclusions"]}
        self.assertEqual(excluded, {})
        self.assertTrue(
            {row["source"] for row in result["unsupported_sources"]} >= {"cmp_database"}
        )
        self.assertTrue(User.objects.filter(pk=user.pk).exists())
        self.assertEqual(AuditEvent.objects.filter(action="privacy.export.create").count(), 1)

    def test_exclusions_are_reported_for_unexported_plan_sources(self):
        user = User.objects.create_user(username="synthetic", email=EMAIL)
        newsletter = PendingNewsletterSignup.objects.create(
            normalized_email=EMAIL, queued_at=timezone.now()
        )
        JobIntent.objects.create(
            handler="core.newsletter.subscribe",
            payload={"signup_id": newsletter.pk},
            key_hash="x" * 64,
            payload_hash="y" * 64,
            available_at=timezone.now(),
        )
        CmpLearnerClaim.objects.create(source_id=7, user_id=user.pk)
        result = self.export()
        excluded = {row["source"]: row for row in result["exclusions"]}
        self.assertEqual(excluded["cb_jobs.JobIntent"]["count"], 1)
        self.assertEqual(excluded["accounts.CmpLearnerClaim"]["count"], 1)
        self.assertNotIn("cb_jobs.JobIntent", result["records"])
        self.assertNotIn("signup_id", json.dumps(result))

    def test_export_rejects_privileged_ambiguous_and_invalid_subjects(self):
        User.objects.create_user(username="staff", email=EMAIL, is_staff=True)
        response = self.post("export", {"email": EMAIL})
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["error"]["code"], "protected_account")
        self.assertNotContains(response, EMAIL, status_code=409)
        for bad in ("*@example.test", "a@example.test,b@example.test", ["x@example.test"]):
            self.assertEqual(self.post("export", {"email": bad}).status_code, 400)

    def test_export_ambiguous_ownership_is_refused(self):
        User.objects.create_user(username="one", email=EMAIL)
        two = User.objects.create_user(username="two", email="two@example.test")
        EmailAddress.objects.create(user=two, email=EMAIL, verified=True)
        response = self.post("export", {"email": EMAIL})
        self.assertEqual(response.json()["error"]["code"], "ambiguous_account")

    def test_export_requires_its_own_scope(self):
        inspect_only = self.make_operator("no-export", (ERASURE_INSPECT, ERASURE_APPLY))
        self.assertEqual(self.post("export", {"email": EMAIL}, token=inspect_only).status_code, 403)
        self.assertEqual(self.post("export", {"email": EMAIL}, token="").status_code, 401)

    def test_apply_requires_an_export_matching_selection_and_content(self):
        user = User.objects.create_user(username="synthetic", email=EMAIL, first_name="Before")
        preview = self.inspect()["preview_token"]
        exported = self.export()["export_token"]

        missing = self.post("apply", {"email": EMAIL, "preview_token": preview, "confirmed": True})
        self.assertEqual(missing.status_code, 400)
        self.assertEqual(
            self.erase(preview, export_token="forged").json()["error"]["code"], "export_required"
        )
        # A value changed after export: same rows, different content.
        User.objects.filter(pk=user.pk).update(first_name="After")
        stale = self.erase(preview, export_token=exported)
        self.assertEqual(stale.json()["error"]["code"], "stale_export")
        self.assertTrue(User.objects.filter(pk=user.pk).exists())
        # A new matching row after export.
        fresh = self.export()["export_token"]
        AcademySignup.objects.create(original_email=EMAIL, normalized_email=EMAIL, kind="waitlist")
        preview = self.inspect()["preview_token"]
        self.assertEqual(
            self.erase(preview, export_token=fresh).json()["error"]["code"], "stale_export"
        )
        self.assertTrue(User.objects.filter(pk=user.pk).exists())
        self.assertEqual(
            self.erase(preview, export_token=self.export()["export_token"]).status_code, 200
        )
        self.assertFalse(User.objects.filter(pk=user.pk).exists())

    def test_export_is_bound_to_the_operator_who_exported(self):
        User.objects.create_user(username="synthetic", email=EMAIL)
        preview = self.inspect()["preview_token"]
        other = self.make_operator("other-operator", (ERASURE_EXPORT,))
        foreign = self.post("export", {"email": EMAIL}, token=other).json()["export_token"]
        self.assertEqual(
            self.erase(preview, export_token=foreign).json()["error"]["code"], "stale_export"
        )


class MailSequencePrivacyTests(PrivacyOperatorCase):
    def setUp(self):
        if "sequenceenrollment" not in apps.get_app_config("cb_mail").models:
            self.skipTest("The current community-base pin has no sequence enrollment model.")
        super().setUp()
        self.enrollment_model = apps.get_model("cb_mail.SequenceEnrollment")
        self.step_model = apps.get_model("cb_mail.SequenceStep")
        self.user = User.objects.create_user(username="synthetic-sequence-owner", email=EMAIL)
        self.other = User.objects.create_user(
            username="unrelated-sequence-owner", email="other@example.invalid"
        )

    def _create_run(self, user):
        now = timezone.now()
        return self.enrollment_model.objects.create(
            user=user,
            key="synthetic-sequence",
            started_at=now,
            next_at=now,
        )

    def _create_step(self, run, day, *, delivery=None):
        return self.step_model.objects.create(
            enrollment=run,
            day=day,
            scheduled_at=run.started_at + timedelta(days=day - 1),
            purpose="synthetic-sequence",
            template_key="synthetic-template",
            delivery=delivery,
        )

    def _create_delivery(self, *, state=EmailDelivery.State.PENDING):
        delivery_id = uuid4()
        job = JobIntent.objects.create(
            handler="cb_mail.deliver",
            payload={"delivery_id": str(delivery_id)},
            key_hash="x" * 64,
            payload_hash="y" * 64,
            available_at=timezone.now(),
        )
        return EmailDelivery.objects.create(
            pk=delivery_id,
            job=job,
            state=state,
            recipient_email=self.user.email,
            recipient_user=self.user,
            purpose="synthetic-sequence",
            idempotency_key="synthetic-sequence-queued",
        )

    def test_preview_export_and_apply_cover_only_the_owned_sequence(self):
        run = self._create_run(self.user)
        delivery = self._create_delivery()
        self._create_step(run, 1, delivery=delivery)
        other_run = self._create_run(self.other)
        other_step = self._create_step(other_run, 1)
        stale = self.inspect()["preview_token"]
        self._create_step(run, 2)
        self.assertEqual(self.erase(stale).json()["error"]["code"], "stale_preview")

        preview = self.inspect()
        exported = self.export()
        for label, count in (("cb_mail.SequenceEnrollment", 1), ("cb_mail.SequenceStep", 2)):
            self.assertEqual(preview["counts"][label], count)
            self.assertNotIn(label, exported["records"])
            self.assertIn(
                {
                    "source": label,
                    "count": count,
                    "reason": "delivery bookkeeping for an email sequence",
                },
                exported["exclusions"],
            )

        response = self.erase(preview["preview_token"], exported["export_token"])
        self.assertEqual(response.status_code, 200, response.content)
        counts = response.json()["deleted_counts"]
        self.assertEqual(counts["cb_mail.SequenceEnrollment"], 1)
        self.assertEqual(counts["cb_mail.SequenceStep"], 2)
        self.assertEqual(counts["cb_mail.EmailDelivery"], 1)
        self.assertEqual(counts["cb_jobs.JobIntent"], 1)
        self.assertEqual(
            AuditEvent.objects.get(action=ERASURE_APPLY, outcome="succeeded").metadata[
                "record_counts"
            ],
            counts,
        )
        self.assertEqual(
            list(self.enrollment_model.objects.values_list("pk", flat=True)), [other_run.pk]
        )
        self.assertEqual(
            list(self.step_model.objects.values_list("pk", flat=True)), [other_step.pk]
        )
        self.assertTrue(self.inspect("verify")["verified"])

    def test_a_foreign_sequence_keeps_its_protected_delivery_outside_erasure(self):
        delivery = self._create_delivery()
        own_run = self._create_run(self.user)
        own_step = self._create_step(own_run, 1)
        foreign_run = self._create_run(self.other)
        foreign_step = self._create_step(foreign_run, 1, delivery=delivery)
        preview = self.inspect()
        self.assertEqual(preview["counts"]["cb_mail.SequenceEnrollment"], 1)
        self.assertEqual(preview["counts"]["cb_mail.SequenceStep"], 1)

        response = self.erase(preview["preview_token"])

        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["error"]["code"], "protected_dependency")
        for row in (own_run, own_step, foreign_run, foreign_step, delivery):
            self.assertTrue(type(row).objects.filter(pk=row.pk).exists())
        self.assertFalse(
            AuditEvent.objects.filter(action=ERASURE_APPLY, outcome="succeeded").exists()
        )

    def test_running_delivery_blocks_erasure_of_the_entire_owned_sequence(self):
        delivery = self._create_delivery(state=EmailDelivery.State.LEASED)
        run = self._create_run(self.user)
        step = self._create_step(run, 1, delivery=delivery)

        response = self.erase(self.inspect()["preview_token"])

        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["error"]["code"], "delivery_in_progress")
        for row in (self.user, run, step, delivery):
            self.assertTrue(type(row).objects.filter(pk=row.pk).exists())


class PrivacyWithoutMailSequenceTests(PrivacyOperatorCase):
    def test_current_pin_never_reports_sequence_sources(self):
        if "sequenceenrollment" in apps.get_app_config("cb_mail").models:
            self.skipTest("This check applies to community-base pins without mail sequences.")
        User.objects.create_user(username="current-pin-privacy-subject", email=EMAIL)
        labels = {"cb_mail.SequenceEnrollment", "cb_mail.SequenceStep"}

        self.assertTrue(labels.isdisjoint(self.inspect()["counts"]))
        exported = self.export()
        self.assertTrue(labels.isdisjoint(exported["records"]))
        self.assertTrue(labels.isdisjoint(item["source"] for item in exported["exclusions"]))


class ExportContractTests(TestCase):
    def test_every_plan_source_is_exported_or_explicitly_excluded(self):
        from accounts.services import privacy_erasure as erasure
        from accounts.services.privacy_export import APPROVED_FIELDS, EXCLUDED_SOURCES

        plan_labels = {
            *(label for label, *_ in erasure._EMAIL_RECORDS),
            *(label for label, _ in erasure._ACCOUNT_RECORDS),
            "accounts.User",
        }
        self.assertFalse(plan_labels - set(APPROVED_FIELDS) - set(EXCLUDED_SOURCES))
        self.assertFalse(set(APPROVED_FIELDS) & set(EXCLUDED_SOURCES))

    def test_approved_fields_resolve_and_never_name_credentials(self):
        from accounts.services.privacy_export import APPROVED_FIELDS

        banned = ("password", "token", "hash", "digest", "secret", "lease", "session_key")
        for label, fields in APPROVED_FIELDS.items():
            model = apps.get_model(label)
            self.assertTrue(fields, label)
            for spec in fields:
                alias, _, path = spec.partition("=")
                self.assertFalse(any(word in alias for word in banned), (label, spec))
                query = model._base_manager.filter(pk__in=[])
                list(query.values(**{alias: F(path)}) if path else query.values(alias))
