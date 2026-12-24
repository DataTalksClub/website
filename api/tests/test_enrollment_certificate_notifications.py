"""Tests for enrollment certificate notification behavior."""

from unittest.mock import patch

from .enrollment_base import (
    CertificateUpdateExpectation,
    EnrollmentDataAPIBase,
)


class EnrollmentCertificateNotificationAPITestCase(EnrollmentDataAPIBase):
    def assert_successful_certificate_notification_result(self, response):
        self.assertEqual(response.status_code, 200)
        result = response.json()
        expectation = CertificateUpdateExpectation(
            result=result,
            success=True,
            updated_count=2,
        )
        self.assert_certificate_update_result(expectation)

    def assert_certificate_notification_urls(self, second_enrollment):
        self.assert_certificate_url(
            self.enrollment, "/certificates/first.pdf"
        )
        self.assert_certificate_url(
            second_enrollment, "/certificates/second.pdf"
        )

    def assert_certificate_notification_sent(self, send_notification):
        send_notification.assert_called_once()
        notified_enrollment = send_notification.call_args.args[0]
        self.assertEqual(notified_enrollment.id, self.enrollment.id)
        self.assertEqual(
            notified_enrollment.certificate_url,
            "/certificates/first.pdf",
        )

    @patch(
        "api.views.enrollment_certificates."
        "send_certificate_ready_mail"
    )
    def test_bulk_update_enrollment_certificates_sends_new_certificate_notifications(
        self,
        send_notification,
    ):
        scenario = self.certificate_notification_scenario()

        response = self.post_certificates_with_callbacks(scenario.data)

        self.assert_successful_certificate_notification_result(response)
        self.assert_certificate_notification_urls(
            scenario.second_enrollment
        )
        self.assert_certificate_notification_sent(send_notification)


class CertificateBatchDurabilityTests(EnrollmentDataAPIBase):
    """One failing notice neither drops the rest of the batch nor hides itself."""

    def batch(self):
        second_user, second_enrollment = self.create_enrolled_user(
            "seconduser", "second@example.com"
        )
        third_user, third_enrollment = self.create_enrolled_user("thirduser", "third@example.com")
        data = self.certificate_payload(
            [
                {"email": self.user.email, "certificate_path": "/certificates/first.pdf"},
                {"email": second_user.email, "certificate_path": "/certificates/second.pdf"},
                {"email": third_user.email, "certificate_path": "/certificates/third.pdf"},
            ]
        )
        return data, second_enrollment, third_enrollment

    def ready_mail_recipients(self):
        from community_base.mail.models import EmailDelivery

        return sorted(
            EmailDelivery.objects.filter(purpose="certificate-ready").values_list(
                "recipient_email", flat=True
            )
        )

    def test_each_new_certificate_gets_a_durable_notice_with_its_job(self):
        from community_base.mail.models import EmailDelivery

        data, _second, _third = self.batch()

        response = self.post_certificates(data)

        self.assertEqual(response.json()["updated_count"], 3)
        self.assertEqual(
            self.ready_mail_recipients(),
            ["second@example.com", "testuser@example.com", "third@example.com"],
        )
        # The notice is a row with a delivery job, not a callback in memory.
        for delivery in EmailDelivery.objects.filter(purpose="certificate-ready"):
            self.assertEqual(delivery.job.handler, "cb_mail.deliver")

    def test_one_failing_notice_keeps_the_rest_and_is_reported_for_a_rerun(self):
        from course_management import package_mail

        data, second_enrollment, third_enrollment = self.batch()
        real_send = package_mail.send_certificate_ready_mail

        def fail_for_second(enrollment):
            if enrollment.pk == second_enrollment.pk:
                raise RuntimeError("mail queue refused this one")
            return real_send(enrollment)

        with (
            patch(
                "api.views.enrollment_certificates.send_certificate_ready_mail",
                side_effect=fail_for_second,
            ),
            self.assertLogs("api.views.enrollment_certificate_delivery", level="ERROR"),
        ):
            response = self.post_certificates(data)

        result = response.json()
        self.assertFalse(result["success"])
        self.assertEqual(result["updated_count"], 2)
        self.assertEqual(
            [(error["code"], error["email"]) for error in result["errors"]],
            [("notification_failed", "second@example.com")],
        )
        # The learners before and after the failure are both notified.
        self.assertEqual(self.ready_mail_recipients(), ["testuser@example.com", "third@example.com"])
        self.assert_certificate_url(self.enrollment, "/certificates/first.pdf")
        self.assert_certificate_url(third_enrollment, "/certificates/third.pdf")
        # The failed one keeps no certificate, so nothing claims it was notified.
        second_enrollment.refresh_from_db()
        self.assertFalse(second_enrollment.certificate_url)

        # Sending the same batch again notifies only the one that was missed.
        rerun = self.post_certificates(data).json()

        self.assertTrue(rerun["success"])
        self.assertEqual(rerun["updated_count"], 3)
        self.assert_certificate_url(second_enrollment, "/certificates/second.pdf")
        self.assertEqual(
            self.ready_mail_recipients(),
            ["second@example.com", "testuser@example.com", "third@example.com"],
        )

    def test_a_batch_that_cannot_be_stored_records_no_notice(self):
        data, second_enrollment, _third = self.batch()

        with (
            patch(
                "api.views.enrollment_certificate_updates.persist_certificate_updates",
                side_effect=RuntimeError("database write failed"),
            ),
            self.assertRaises(RuntimeError),
        ):
            self.post_certificates(data)

        # Nothing half-done: no notice for a certificate that was not stored,
        # so the re-run starts from the beginning.
        self.assertEqual(self.ready_mail_recipients(), [])
        second_enrollment.refresh_from_db()
        self.assertFalse(second_enrollment.certificate_url)
