"""Tests for operator cohort package-mail preview and explicit test-send API."""

from __future__ import annotations

import json
from datetime import date

from community_base.mail.models import EmailDelivery
from django.test import Client, TestCase

from accounts.models import Token, User
from api.tests.staff_credentials import issue_staff_bearer
from course_management.package_mail import (
    send_enrollment_confirmation_mail,
    send_registration_confirmation_mail,
)
from courses.models.cohort import (
    Cohort,
    CourseRegistration,
    Enrollment,
    RegistrationCampaign,
)
from courses.models.pending_registration import PendingCourseRegistration
from courses.registration_confirmation import issue_confirmation_token


class CoursePackageMailAPITests(TestCase):
    staff_user: User
    staff_auth: str
    learner: User
    learner_token: Token
    cohort: Cohort
    campaign: RegistrationCampaign

    @classmethod
    def setUpTestData(cls):
        cls.staff_user = User.objects.create_user(
            username="course_ops",
            email="ops@example.com",
            password="test-password",
            is_staff=True,
        )
        cls.staff_auth = issue_staff_bearer(cls.staff_user)

        cls.learner = User.objects.create_user(
            username="learner1",
            email="learner@example.com",
            password="test-password",
        )
        cls.learner_token = Token.objects.create(user=cls.learner)

        cls.cohort = Cohort.objects.create(
            slug="de-zoomcamp-2027",
            identifier="2027",
            title="Data Engineering Zoomcamp 2027",
            description="DE Zoomcamp 2027 cohort",
            start_date=date(2027, 1, 18),
            end_date=date(2027, 4, 12),
            visible=True,
            finished=False,
        )
        cls.campaign = RegistrationCampaign.objects.create(
            slug="de-zoomcamp",
            title="Data Engineering Zoomcamp",
            edition_label="2027 cohort",
            current_course=cls.cohort,
            is_active=True,
        )

    def setUp(self):
        self.client = Client()
        self.preview_url = f"/api/courses/{self.cohort.slug}/package-mail/preview/"
        self.test_send_url = f"/api/courses/{self.cohort.slug}/package-mail/test-send/"

    def _post(self, url: str, body: dict, *, auth: str | None = None):
        if auth is not None:
            return self.client.post(
                url,
                data=json.dumps(body),
                content_type="application/json",
                HTTP_AUTHORIZATION=auth,
            )
        return self.client.post(
            url,
            data=json.dumps(body),
            content_type="application/json",
        )

    def test_requires_authentication_and_staff_scope(self):
        anon = self._post(self.preview_url, {"purpose": "course-registration-confirmation"})
        self.assertEqual(anon.status_code, 401)

        non_staff = self._post(
            self.preview_url,
            {"purpose": "course-registration-confirmation"},
            auth=f"Token {self.learner_token.key}",
        )
        self.assertEqual(non_staff.status_code, 403)

        non_staff_send = self._post(
            self.test_send_url,
            {
                "purpose": "course-registration-confirmation",
                "recipient": "orin@datatalks.club",
                "confirm": True,
            },
            auth=f"Token {self.learner_token.key}",
        )
        self.assertEqual(non_staff_send.status_code, 403)
        self.assertEqual(EmailDelivery.objects.count(), 0)

    def test_preview_registration_confirmation_renders_without_mutating_db(self):
        response = self._post(
            self.preview_url,
            {"purpose": "course-registration-confirmation", "recipient_name": "Orin"},
            auth=self.staff_auth,
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["cohort_slug"], "de-zoomcamp-2027")
        self.assertEqual(data["campaign_slug"], "de-zoomcamp")
        self.assertEqual(data["purpose"], "course-registration-confirmation")
        self.assertIn("Data Engineering Zoomcamp 2027", data["subject"])
        self.assertIn("Hi Orin,", data["plain_text"])
        self.assertIn("January 18, 2027", data["plain_text"])
        self.assertIn("/courses/de-zoomcamp/2027", data["plain_text"])
        self.assertIn("preview-token-not-valid", data["context"]["confirmation_url"])
        self.assertEqual(EmailDelivery.objects.count(), 0)
        self.assertEqual(CourseRegistration.objects.count(), 0)
        self.assertEqual(Enrollment.objects.count(), 0)
        self.assertEqual(PendingCourseRegistration.objects.count(), 0)

    def test_preview_enrollment_confirmation_and_registration_flow_purposes(self):
        for purpose, expected_snippet in (
            ("enrollment-confirmation", "Data Engineering Zoomcamp 2027 (2027)"),
            ("course-registered", "You're registered for"),
            ("course-registration-pending", "Confirm your email address"),
        ):
            with self.subTest(purpose=purpose):
                response = self._post(
                    self.preview_url,
                    {"purpose": purpose},
                    auth=self.staff_auth,
                )
                self.assertEqual(response.status_code, 200)
                data = response.json()
                self.assertEqual(data["purpose"], purpose)
                self.assertIn(expected_snippet, data["plain_text"])
        self.assertEqual(EmailDelivery.objects.count(), 0)

    def test_preview_rejects_unknown_purpose(self):
        response = self._post(
            self.preview_url,
            {"purpose": "not-a-real-purpose"},
            auth=self.staff_auth,
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["code"], "unsupported_purpose")

    def test_test_send_requires_explicit_confirmation_and_single_recipient(self):
        missing_confirm = self._post(
            self.test_send_url,
            {
                "purpose": "course-registration-confirmation",
                "recipient": "orin@datatalks.club",
            },
            auth=self.staff_auth,
        )
        self.assertEqual(missing_confirm.status_code, 400)
        self.assertEqual(missing_confirm.json()["code"], "confirmation_required")

        multi_recipient = self._post(
            self.test_send_url,
            {
                "purpose": "course-registration-confirmation",
                "recipient": "orin@datatalks.club,other@example.com",
                "confirm": True,
            },
            auth=self.staff_auth,
        )
        self.assertEqual(multi_recipient.status_code, 400)
        self.assertEqual(multi_recipient.json()["code"], "invalid_recipient")

        for arbitrary in ("learner@example.com", "alexey@datatalks.club"):
            with self.subTest(recipient=arbitrary):
                refused = self._post(
                    self.test_send_url,
                    {
                        "purpose": "course-registration-confirmation",
                        "recipient": arbitrary,
                        "confirm": True,
                    },
                    auth=self.staff_auth,
                )
                self.assertEqual(refused.status_code, 400)
                self.assertEqual(refused.json()["code"], "recipient_not_allowed")
        self.assertEqual(EmailDelivery.objects.count(), 0)

    def test_test_send_creates_single_audited_delivery_without_cohort_mutation(self):
        user_count_before = User.objects.count()
        response = self._post(
            self.test_send_url,
            {
                "purpose": "course-registration-confirmation",
                "recipient": "orin@datatalks.club",
                "confirm": True,
                "recipient_name": "Orin",
            },
            auth=self.staff_auth,
        )
        self.assertEqual(response.status_code, 202)
        data = response.json()
        self.assertEqual(data["recipient"], "orin@datatalks.club")
        self.assertEqual(data["purpose"], "course-registration-confirmation")
        self.assertTrue(data["idempotency_key"].startswith("operator-test:"))
        self.assertEqual(EmailDelivery.objects.count(), 1)

        delivery = EmailDelivery.objects.get(pk=data["delivery_id"])
        self.assertEqual(delivery.recipient_email, "orin@datatalks.club")
        self.assertIsNone(delivery.recipient_user_id)
        self.assertEqual(delivery.purpose, "course-registration-confirmation")

        # A repeated call replays the same delivery: no second email is queued.
        replay = self._post(
            self.test_send_url,
            {
                "purpose": "course-registration-confirmation",
                "recipient": "orin@datatalks.club",
                "confirm": True,
                "recipient_name": "Orin",
            },
            auth=self.staff_auth,
        )
        self.assertEqual(replay.status_code, 202)
        self.assertEqual(replay.json()["delivery_id"], data["delivery_id"])
        self.assertEqual(EmailDelivery.objects.count(), 1)

        # No learner, registration, or enrollment rows were touched.
        self.assertEqual(User.objects.count(), user_count_before)
        self.assertEqual(CourseRegistration.objects.count(), 0)
        self.assertEqual(Enrollment.objects.count(), 0)
        self.assertEqual(PendingCourseRegistration.objects.count(), 0)

    def test_operator_test_send_preserves_ordinary_confirmation_and_enrollment_idempotency(self):
        reg_test = self._post(
            self.test_send_url,
            {
                "purpose": "course-registration-confirmation",
                "recipient": "orin@datatalks.club",
                "confirm": True,
            },
            auth=self.staff_auth,
        )
        self.assertEqual(reg_test.status_code, 202)

        enr_test = self._post(
            self.test_send_url,
            {
                "purpose": "enrollment-confirmation",
                "recipient": "orin@datatalks.club",
                "confirm": True,
            },
            auth=self.staff_auth,
        )
        self.assertEqual(enr_test.status_code, 202)

        registration = CourseRegistration.objects.create(
            campaign=self.campaign,
            course=self.cohort,
            user=self.learner,
            email=self.learner.email,
            email_normalized=self.learner.email,
        )
        issue_confirmation_token(registration)
        reg_delivery = send_registration_confirmation_mail(registration)
        self.assertIsNotNone(reg_delivery)
        self.assertNotEqual(str(reg_delivery.id), reg_test.json()["delivery_id"])

        enrollment = Enrollment.objects.create(course=self.cohort, student=self.learner)
        enr_delivery = send_enrollment_confirmation_mail(enrollment)
        self.assertIsNotNone(enr_delivery)
        self.assertNotEqual(str(enr_delivery.id), enr_test.json()["delivery_id"])
        self.assertEqual(EmailDelivery.objects.count(), 4)
