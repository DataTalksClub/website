from typing import Any
from unittest.mock import patch

from community_base.jobs.models import JobIntent
from community_base.mail.models import EmailDelivery
from community_base.mail.service import MailConflict, MailError
from django.db import transaction
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils.dateparse import parse_date

from accounts.models import User
from course_management.package_mail import (
    mail_idempotency_key,
    send_certificate_ready_mail,
    send_package_mail,
    send_registration_confirmation_mail,
)
from courses.models import (
    Cohort,
    Course,
    CourseRegistration,
    Enrollment,
    RegistrationCampaign,
)
from courses.services.enrollment import enroll_learner
from test_support.learner_profile import give_confirmed_learner_profile

FLOW_SETTINGS = {
    "PUBLIC_BASE_URL": "https://courses.example.com",
}


def create_cohort(**overrides):
    course = Course.objects.create(slug="ml", title="ML")
    defaults = {
        "slug": "ml-zoomcamp-2026",
        "title": "ML Zoomcamp 2026",
        "course": course,
        "identifier": "2026",
        "start_date": parse_date("2026-09-14"),
    }
    defaults.update(overrides)
    return Cohort.objects.create(**defaults)


def create_registration(cohort, **overrides):
    campaign = RegistrationCampaign.objects.create(
        slug="ml-zoomcamp",
        title="ML Zoomcamp",
        current_course=cohort,
    )
    defaults = {
        "campaign": campaign,
        "course": cohort,
        "email": "Student@Example.com",
        "name": "Student One",
        "company_name": "Acme Data",
        "country": "Germany",
        "region": "Europe",
        "role": CourseRegistration.Role.DATA_ENGINEER,
        "accepted_newsletter": True,
    }
    defaults.update(overrides)
    return CourseRegistration.objects.create(**defaults)


def create_user(email):
    return User.objects.create_user(
        username=email.split("@")[0],
        email=email,
        password="password",
    )


#: What the ``slack-access`` template requires (``core.mail_required`` checks it).
SLACK_ACCESS_CONTEXT = {
    "invite_url": "https://datatalks.club/community/slack/invite/1",
    "expires_at": "20 December 2026, 10:00 UTC",
    "request_url": "https://datatalks.club/community/slack/",
}


class RegistrationConfirmationMailTest(TestCase):
    @override_settings(**FLOW_SETTINGS)
    def test_registration_confirmation_is_recorded_for_the_purpose(self):
        cohort = create_cohort()
        registration = create_registration(cohort)
        # Every caller issues a token first: the mail is the confirmation link.
        registration.email_confirmation_token = "token-1"

        delivery = send_registration_confirmation_mail(registration)

        self.assertIsNotNone(delivery)
        self.assertEqual(delivery.purpose, "course-registration-confirmation")
        self.assertEqual(delivery.recipient_email, "student@example.com")
        self.assertTrue(
            delivery.idempotency_key.startswith(f"registration-confirmation:{registration.pk}:")
        )
        self.assertIn("token-1", delivery.context_data["confirmation_url"])
        self.assertEqual(delivery.category, "email_course_updates")
        self.assertEqual(
            delivery.context_data["course_title"],
            "ML Zoomcamp 2026",
        )
        self.assertEqual(
            delivery.context_data["start_date"],
            "September 14, 2026",
        )
        self.assertTrue(
            delivery.context_data["course_url"].endswith("/2026"),
        )

    @override_settings(**FLOW_SETTINGS)
    def test_replaying_the_registration_returns_the_original_delivery(self):
        cohort = create_cohort()
        registration = create_registration(cohort)
        registration.email_confirmation_token = "token-1"
        first = send_registration_confirmation_mail(registration)

        second = send_registration_confirmation_mail(registration)

        self.assertEqual(second.pk, first.pk)
        self.assertEqual(EmailDelivery.objects.count(), 1)


class RegistrationConfirmationRelayContextTests(TestCase):
    """Every confirmation send must satisfy Relay's required template context.

    Relay rejects an empty string for any name in the template's
    ``required_context`` (prod answered 400 validation_error on
    ``context.start_date`` + ``context.verify_email_prompt`` for a cohort
    with no start date and an anonymous registrant). These tests mirror
    that rule against the committed template: with no course at all, and
    with a course that announces no start date, the recorded delivery
    context must still carry a non-empty value for every required name.
    Only ``start_date`` and ``verify_email_prompt`` may stay empty, and
    the template declares exactly those two optional.
    """

    @staticmethod
    def _template():
        from core import mail_templates

        templates = {template.key: template for template in mail_templates.load_templates()}
        return templates["course-registration-confirmation"]

    def _assert_relay_accepts(self, delivery):
        # Mirrors Relay's validate_context_requirements
        # (relay mailing/services/transactional_catalog.py): every required
        # name must be present and neither None nor "". Extra context keys
        # the template never uses are ignored by that validator.
        missing = [
            name
            for name in self._template().required_context
            if not delivery.context_data.get(name)
        ]
        self.assertEqual(missing, [])

    @override_settings(**FLOW_SETTINGS)
    def test_optional_keys_are_exactly_start_date_and_verify_prompt(self):
        template = self._template()
        self.assertEqual(
            template.optional_context,
            ("start_date", "suggested_courses", "verify_email_prompt"),
        )
        self.assertNotIn("start_date", template.required_context)
        self.assertNotIn("verify_email_prompt", template.required_context)

    def test_confirmation_link_block_says_where_the_email_may_hide(self):
        # CMP e70a705 + deliverability steps: Spam -> Not spam, Promotions ->
        # Primary, and a short reply, as one plain paragraph next to the link.
        body = self._template().body
        link_block = body.split("{% if confirmation_url %}", 1)[1].split("{% endif %}", 1)[0]
        self.assertIn("Not spam", link_block)
        self.assertIn("Promotions", link_block)
        self.assertIn("Primary", link_block)
        self.assertIn('"Looking forward to learning"', link_block)
        self.assertNotIn("**", link_block)

    @override_settings(**FLOW_SETTINGS)
    def test_send_pins_the_recorded_catalog_version(self):
        # Relay validates a send's context against the version the delivery
        # pins. Its first catalog versions still required start_date and
        # verify_email_prompt, and prod answered 400 validation_error on
        # them, so the send must resolve the version import_mail_templates
        # recorded from the catalog instead of the package's unresolved
        # default 1.
        from core.models import MailTemplatePublication

        MailTemplatePublication.objects.create(
            key="course-registration-confirmation",
            version=4,
        )
        cohort = create_cohort(start_date=None)
        registration = create_registration(cohort)
        from courses.registration_confirmation import issue_confirmation_token

        issue_confirmation_token(registration)

        delivery = send_registration_confirmation_mail(registration)

        self.assertIsNotNone(delivery)
        self.assertEqual(delivery.template_version, 4)
        self._assert_relay_accepts(delivery)

    @override_settings(**FLOW_SETTINGS)
    def test_send_without_a_recorded_catalog_version_stays_at_the_package_default(self):
        cohort = create_cohort(start_date=None)
        registration = create_registration(cohort)
        from courses.registration_confirmation import issue_confirmation_token

        issue_confirmation_token(registration)

        delivery = send_registration_confirmation_mail(registration)

        self.assertIsNotNone(delivery)
        self.assertEqual(delivery.template_version, 1)

    @override_settings(**FLOW_SETTINGS)
    def test_registration_without_any_course_falls_back_to_campaign(self):
        from courses.registration_confirmation import issue_confirmation_token

        campaign = RegistrationCampaign.objects.create(
            slug="future-camp",
            title="Future Camp",
        )
        registration = CourseRegistration.objects.create(
            campaign=campaign,
            course=None,
            email="future@example.com",
            name="Future Learner",
            country="Germany",
            region="Europe",
            role=CourseRegistration.Role.DATA_ENGINEER,
            accepted_newsletter=True,
        )
        self.assertIsNone(registration.course)
        issue_confirmation_token(registration)

        delivery = send_registration_confirmation_mail(registration)

        self.assertIsNotNone(delivery)
        self.assertEqual(delivery.context_data["course_title"], "Future Camp")
        self.assertTrue(delivery.context_data["course_url"])
        self.assertTrue(delivery.context_data["confirmation_url"])
        self.assertEqual(delivery.context_data["verify_email_prompt"], "")
        self._assert_relay_accepts(delivery)

    @override_settings(**FLOW_SETTINGS)
    def test_registration_with_dateless_course_is_accepted(self):
        from courses.registration_confirmation import issue_confirmation_token

        cohort = create_cohort(start_date=None)
        registration = create_registration(cohort)
        issue_confirmation_token(registration)

        delivery = send_registration_confirmation_mail(registration)

        self.assertIsNotNone(delivery)
        self.assertEqual(delivery.context_data["course_title"], cohort.title)
        self.assertEqual(delivery.context_data["start_date"], "")
        self.assertEqual(delivery.context_data["verify_email_prompt"], "")
        self.assertTrue(delivery.context_data["confirmation_url"])
        self._assert_relay_accepts(delivery)

    @override_settings(**FLOW_SETTINGS)
    def test_cleared_course_falls_back_to_campaign_current_course(self):
        # The write-time backfill sets course from current_course, so a
        # registration with no course but a promoting campaign only exists
        # for rows cleared afterwards (legacy rows, rotation): the
        # send-time fallback must still resolve the current course.
        from courses.registration_confirmation import issue_confirmation_token

        cohort = create_cohort(start_date=None)
        campaign = RegistrationCampaign.objects.create(
            slug="rotating-camp",
            title="Rotating Camp",
            current_course=cohort,
        )
        registration = CourseRegistration.objects.create(
            campaign=campaign,
            course=cohort,
            email="rotating@example.com",
            name="Rotating Learner",
            country="Germany",
            region="Europe",
            role=CourseRegistration.Role.DATA_ENGINEER,
            accepted_newsletter=True,
        )
        CourseRegistration.objects.filter(pk=registration.pk).update(course=None)
        registration.refresh_from_db()
        self.assertIsNone(registration.course)
        issue_confirmation_token(registration)

        delivery = send_registration_confirmation_mail(registration)

        self.assertIsNotNone(delivery)
        self.assertEqual(delivery.context_data["course_title"], cohort.title)
        self.assertTrue(delivery.context_data["course_url"])
        self.assertTrue(delivery.context_data["confirmation_url"])
        self._assert_relay_accepts(delivery)


def enrollment_confirmations():
    return EmailDelivery.objects.filter(purpose="enrollment-confirmation")


def mail_jobs():
    return JobIntent.objects.filter(handler="cb_mail.deliver")


def assert_enrollment_confirmation(test, enrollment, user):
    """One delivery with the enrollment-confirmation contract (#460)."""

    delivery = enrollment_confirmations().get()
    test.assertEqual(delivery.recipient_email, user.email)
    test.assertEqual(
        delivery.idempotency_key,
        f"enrollment-confirmation:{enrollment.pk}",
    )
    test.assertEqual(delivery.category, "email_course_updates")
    test.assertEqual(delivery.recipient_user, user)
    test.assertEqual(
        delivery.context_data["course_title"],
        enrollment.course.title,
    )
    test.assertIn("cohort_name", delivery.context_data)
    test.assertIn("course_url", delivery.context_data)
    return delivery


class EnrollmentConfirmationMailTest(TestCase):
    """The confirmation is an effect of the live enrollment action (#460)."""

    def assert_confirmation_for(self, enrollment, user):
        delivery = assert_enrollment_confirmation(self, enrollment, user)
        self.assertEqual(delivery.recipient_email, "student@example.com")
        self.assertEqual(delivery.context_data["course_title"], "ML Zoomcamp 2026")
        self.assertEqual(
            delivery.context_data["cohort_name"],
            "ML Zoomcamp 2026 (2026)",
        )
        self.assertTrue(delivery.context_data["course_url"].endswith("/2026"))
        return delivery

    @override_settings(**FLOW_SETTINGS)
    def test_creating_an_enrollment_row_sends_no_mail(self):
        cohort = create_cohort()
        user = create_user("student@example.com")

        with self.captureOnCommitCallbacks(execute=True) as callbacks:
            Enrollment.objects.create(student=user, course=cohort)

        # Other on-commit work (e.g. the member-home cache) may run; nothing
        # from Slack access does, and no mail is queued.
        self.assertFalse([c for c in callbacks if c.__module__.startswith("slack_access")])
        self.assertEqual(EmailDelivery.objects.count(), 0)
        self.assertEqual(mail_jobs().count(), 0)

    @override_settings(**FLOW_SETTINGS)
    def test_enrolling_records_the_confirmation_with_the_enrollment(self):
        cohort = create_cohort()
        user = create_user("student@example.com")

        with self.captureOnCommitCallbacks(execute=False) as callbacks:
            enrollment, created = enroll_learner(user, cohort)

        self.assertTrue(created)
        self.assertFalse([c for c in callbacks if c.__module__.startswith("slack_access")])
        # No on-commit callback has run: the delivery and its job are rows in
        # the enrollment's own transaction, not a single attempt after it.
        self.assert_confirmation_for(enrollment, user)
        self.assertEqual(mail_jobs().count(), 1)

    @override_settings(**FLOW_SETTINGS)
    def test_a_confirmation_that_cannot_be_recorded_does_not_block_the_enrollment(self):
        cohort = create_cohort()
        user = create_user("student@example.com")

        with (
            patch(
                "courses.services.enrollment.send_enrollment_confirmation_mail",
                side_effect=RuntimeError("mail app refused the address"),
            ),
            self.assertLogs("courses.services.enrollment", level="ERROR") as logs,
        ):
            enrollment, created = enroll_learner(user, cohort)

        self.assertTrue(created)
        self.assertTrue(Enrollment.objects.filter(pk=enrollment.pk).exists())
        self.assertEqual(logs.records[0].__dict__["enrollment_id"], enrollment.pk)

    @override_settings(**FLOW_SETTINGS)
    def test_enrolling_again_returns_the_enrollment_without_mail(self):
        cohort = create_cohort()
        user = create_user("student@example.com")
        existing = Enrollment.objects.create(student=user, course=cohort)

        with self.captureOnCommitCallbacks(execute=True):
            enrollment, created = enroll_learner(user, cohort)

        self.assertFalse(created)
        self.assertEqual(enrollment.pk, existing.pk)
        self.assertEqual(EmailDelivery.objects.count(), 0)

    @override_settings(**FLOW_SETTINGS)
    def test_a_rolled_back_enrollment_sends_nothing(self):
        cohort = create_cohort()
        user = create_user("student@example.com")

        with self.captureOnCommitCallbacks(execute=True):
            with self.assertRaises(RuntimeError):
                with transaction.atomic():
                    enroll_learner(user, cohort)
                    raise RuntimeError("roll back")

        self.assertEqual(Enrollment.objects.count(), 0)
        self.assertEqual(EmailDelivery.objects.count(), 0)
        self.assertEqual(mail_jobs().count(), 0)

    @override_settings(**FLOW_SETTINGS)
    def test_a_learner_without_email_is_enrolled_without_mail(self):
        cohort = create_cohort()
        user = User.objects.create_user(username="no-email", email="", password="password")

        with self.captureOnCommitCallbacks(execute=True):
            _, created = enroll_learner(user, cohort)

        self.assertTrue(created)
        self.assertEqual(Enrollment.objects.filter(student=user).count(), 1)
        self.assertEqual(EmailDelivery.objects.count(), 0)

    @override_settings(**FLOW_SETTINGS)
    def test_first_enrollment_form_post_confirms_and_an_update_does_not(self):
        cohort = create_cohort()
        user = create_user("student@example.com")
        give_confirmed_learner_profile(user)
        self.client.force_login(user)
        url = reverse(
            "cohort_enrollment",
            kwargs={"course_slug": "ml", "cohort_identifier": "2026"},
        )

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(Enrollment.objects.count(), 0)
        self.assertEqual(EmailDelivery.objects.count(), 0)

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                url,
                {"display_name": "Student", "display_on_leaderboard": "on"},
            )
        self.assertEqual(response.status_code, 302)
        enrollment = Enrollment.objects.get(student=user, course=cohort)
        self.assert_confirmation_for(enrollment, user)

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(url, {"display_name": "Renamed"})
        self.assertEqual(response.status_code, 302)
        enrollment.refresh_from_db()
        self.assertEqual(enrollment.display_name, "Renamed")
        self.assertEqual(EmailDelivery.objects.count(), 1)
        self.assertEqual(mail_jobs().count(), 1)


class CertificateReadyMailTest(TestCase):
    @override_settings(**FLOW_SETTINGS)
    def test_certificate_ready_is_recorded_for_the_graduate(self):
        cohort = create_cohort()
        user = create_user("graduate@example.com")
        enrollment = Enrollment.objects.create(student=user, course=cohort)
        enrollment.certificate_url = "certificates/student.pdf"
        enrollment.save()

        delivery = send_certificate_ready_mail(enrollment)

        self.assertIsNotNone(delivery)
        self.assertEqual(delivery.purpose, "certificate-ready")
        self.assertEqual(delivery.recipient_email, "graduate@example.com")
        self.assertEqual(
            delivery.idempotency_key,
            f"certificate-available:{enrollment.pk}",
        )
        self.assertEqual(
            delivery.context_data["certificate_url"],
            "https://courses.example.com/certificates/student.pdf",
        )

    @override_settings(**FLOW_SETTINGS)
    def test_enrollment_without_certificate_sends_nothing(self):
        cohort = create_cohort()
        user = create_user("graduate@example.com")
        enrollment = Enrollment.objects.create(student=user, course=cohort)

        self.assertIsNone(send_certificate_ready_mail(enrollment))
        self.assertEqual(EmailDelivery.objects.count(), 0)


class PackageMailAdapterTest(TestCase):
    def test_idempotency_keys_are_sanitized_and_bounded(self):
        key = mail_idempotency_key("deadline-reminder:24h", "enrollment/7", "a b")
        self.assertEqual(key, "deadline-reminder:24h:enrollment-7:a-b")
        self.assertEqual(
            len(mail_idempotency_key("x" * 500)),
            200,
        )

    def test_replay_returns_the_original_delivery(self):
        user = create_user("replay@example.com")
        kwargs = {
            "purpose": "slack-access",
            "to": "replay@example.com",
            "context": SLACK_ACCESS_CONTEXT,
            "idempotency_key": "slack-access:test-1",
            "category": "email_course_updates",
            "user": user,
        }
        first = send_package_mail(**kwargs)

        second = send_package_mail(**kwargs)

        self.assertEqual(second.pk, first.pk)
        self.assertEqual(EmailDelivery.objects.count(), 1)

    def test_conflicting_replay_is_rejected(self):
        create_user("conflict@example.com")
        base: dict[str, Any] = {
            "to": "conflict@example.com",
            "idempotency_key": "slack-access:conflict",
            "context": SLACK_ACCESS_CONTEXT,
        }
        send_package_mail(purpose="slack-access", **base)

        with self.assertRaises(MailConflict):
            send_package_mail(
                purpose="certificate-ready",
                context={
                    "course_title": "ML",
                    "certificate_url": "https://x.example.com",
                },
                to=base["to"],
                idempotency_key=base["idempotency_key"],
            )

    def test_invalid_recipient_is_a_programming_error(self):
        create_user("bad@example.com")
        with self.assertRaises(MailError):
            send_package_mail(
                purpose="slack-access",
                to="not-an-email",
                context=SLACK_ACCESS_CONTEXT,
                idempotency_key="slack-access:bad-recipient",
            )
