"""End-to-end tests for DTC certificate unification and self-service name correction/reissue."""

from typing import Any
from unittest.mock import MagicMock, patch

from community_base.coursework.models import CertificateReissueItem, ProfileNameCorrectionAudit
from community_base.curriculum.models import Certificate as CBCertificate
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse

from courses.certificate_pages import cb_certificate_for_address, recipient_name
from courses.models.certificate import CertificateSigner, CertificateTemplate
from courses.models.cohort import Cohort, Course, Enrollment, resolve_leaderboard_display_name
from courses.models.learner_profile import LearnerProfile
from courses.models.project import Project, ProjectSubmission
from courses.services.certificates import graduates, issue_certificates

User = get_user_model()


@override_settings(
    BANNER_GENERATOR_URL="https://banners.example.com/render",
    BANNER_GENERATOR_TOKEN="secret-token",
    CERTIFICATE_AWS_ACCESS_KEY_ID="test-key",
    CERTIFICATE_AWS_SECRET_ACCESS_KEY="test-secret",
    CERTIFICATE_AWS_REGION="eu-west-1",
)
class DTCCertificateUnificationAndReissueTests(TestCase):
    course: Course
    cohort: Cohort
    template: CertificateTemplate
    project: Project
    student_a: Any
    enrollment_a: Enrollment
    student_b: Any
    enrollment_b: Enrollment

    @classmethod
    def setUpTestData(cls):
        cls.course = Course.objects.create(slug="ml-zoomcamp", title="ML Zoomcamp")
        cls.cohort = Cohort.objects.create(
            course=cls.course,
            slug="ml-zoomcamp-2026",
            identifier="2026",
            title="ML Zoomcamp 2026",
            year=2026,
            min_projects_to_pass=1,
        )
        cls.template = CertificateTemplate.objects.create(
            course=cls.course,
            banner_template="dtc-cohort-certificate",
            banner_size="zoomcamp-certificate",
            url_base="https://certificate.datatalks.club",
            s3_bucket="certificate.datatalks.club",
            cloudfront_distribution_id="EDTC123456",
        )
        CertificateSigner.objects.create(
            cohort=cls.cohort,
            instructor_name="Ada Teacher",
            instructor_title="Instructor",
            signature_image="data:image/png;base64,iVBORw0KGgo=",
        )
        cls.project = Project.objects.create(
            course=cls.cohort,
            slug="capstone",
            title="Capstone",
            submission_due_date="2026-04-01T23:59:00Z",
            peer_review_due_date="2026-04-08T23:59:00Z",
        )

        cls.student_a = User.objects.create_user(
            username="alice",
            email="alice@example.com",
            password="pw",
            first_name="Alice",
            last_name="Typo",
        )
        LearnerProfile.objects.create(user=cls.student_a, certificate_name="Alice Typo")
        cls.enrollment_a = Enrollment.objects.create(
            student=cls.student_a,
            course=cls.cohort,
            display_name="Anon Alice",
            display_public_profile=True,
        )
        ProjectSubmission.objects.create(
            enrollment=cls.enrollment_a,
            student=cls.student_a,
            project=cls.project,
            github_link="https://github.com/alice/capstone",
            passed=True,
        )

        cls.student_b = User.objects.create_user(
            username="bob",
            email="bob@example.com",
            password="pw",
            first_name="Bob",
            last_name="Untouched",
        )
        LearnerProfile.objects.create(user=cls.student_b, certificate_name="Bob Untouched")
        cls.enrollment_b = Enrollment.objects.create(
            student=cls.student_b,
            course=cls.cohort,
            display_name="Anon Bob",
            display_public_profile=True,
        )
        ProjectSubmission.objects.create(
            enrollment=cls.enrollment_b,
            student=cls.student_b,
            project=cls.project,
            github_link="https://github.com/bob/capstone",
            passed=True,
        )

    def test_issue_unifies_onto_cb_certificate_and_reissues_on_name_correction(self):
        s3 = MagicMock()
        cf = MagicMock()
        render_payloads = []

        def fake_post(url, json=None, headers=None, timeout=None):
            render_payloads.append(json)
            resp = MagicMock()
            resp.status_code = 200
            resp.content = f"RENDERED:{json['data']['name']}:{json['format']}".encode()
            return resp

        with patch("courses.services.certificates.requests.post", side_effect=fake_post):
            issued = issue_certificates(self.cohort, s3_client=s3, cloudfront_client=cf)

        self.assertEqual(len(issued), 2)
        self.enrollment_a.refresh_from_db()
        self.enrollment_b.refresh_from_db()

        # Unification: cb_curriculum.Certificate exists for both and is the serving record
        cb_cert_a = CBCertificate.objects.get(enrollment__user=self.student_a)
        cb_cert_b = CBCertificate.objects.get(enrollment__user=self.student_b)
        self.assertEqual(cb_cert_a.url, self.enrollment_a.certificate_url)
        self.assertEqual(cb_cert_b.url, self.enrollment_b.certificate_url)

        cert_id_a = cb_cert_a.url.rsplit("/", 1)[-1].removesuffix(".pdf")
        self.assertEqual(
            cb_certificate_for_address("ml-zoomcamp", 2026, cert_id_a).pk,
            cb_cert_a.pk,
        )

        # Student A corrects their profile name via shared Community Base flow
        self.client.force_login(self.student_a)
        s3.put_object.reset_mock()
        cf.create_invalidation.reset_mock()
        render_payloads.clear()

        mock_boto = MagicMock()

        def fake_boto3_client(service, **kwargs):
            return s3 if service == "s3" else cf

        mock_boto.side_effect = fake_boto3_client

        with (
            patch("courses.services.certificates.requests.post", side_effect=fake_post),
            patch("boto3.client", side_effect=fake_boto3_client),
        ):
            resp = self.client.post(
                reverse("coursework_name_correction"),
                {"profile_name": "Alice Corrected", "confirm": "1"},
            )
        self.assertEqual(resp.status_code, 302)

        # Profile name updated everywhere (single source)
        profile_a = LearnerProfile.objects.get(user=self.student_a)
        self.assertEqual(profile_a.certificate_name, "Alice Corrected")
        self.assertEqual(recipient_name(self.enrollment_a), "Alice Corrected")

        # Leaderboard uses the corrected profile name
        self.assertEqual(
            resolve_leaderboard_display_name(
                display_public_profile=True,
                enrollment_display_name=self.enrollment_a.display_name,
                profile_name=profile_a.certificate_name,
                user_full_name=self.student_a.get_full_name(),
            ),
            "Alice Corrected",
        )

        # Future issuance uses the corrected profile name
        grad_a = [g for g in graduates(self.cohort) if g.enrollment_id == self.enrollment_a.pk][0]
        self.assertEqual(grad_a.name, "Alice Corrected")

        # Reissued at the SAME URL, S3 replaced, CloudFront invalidated
        cb_cert_a.refresh_from_db()
        self.assertEqual(cb_cert_a.url, self.enrollment_a.certificate_url)
        self.assertEqual(len(render_payloads), 2)  # pdf + png for Student A only
        self.assertTrue(all(p["data"]["name"] == "Alice Corrected" for p in render_payloads))
        self.assertEqual(s3.put_object.call_count, 2)
        cf.create_invalidation.assert_called_once()
        invalidated_items = cf.create_invalidation.call_args.kwargs["InvalidationBatch"]["Paths"][
            "Items"
        ]
        self.assertIn(f"/ml-zoomcamp/2026/{cert_id_a}.pdf", invalidated_items)
        self.assertIn(f"/ml-zoomcamp/2026/{cert_id_a}.png", invalidated_items)

        # Public certificate page at unchanged URL shows the new name & LinkedIn add link
        head_resp = MagicMock()
        head_resp.status_code = 200
        with patch("courses.certificate_pages.requests.head", return_value=head_resp):
            page_resp = self.client.get(
                reverse("course_certificate_page", args=["ml-zoomcamp", 2026, cert_id_a])
            )
        self.assertEqual(page_resp.status_code, 200)
        self.assertContains(page_resp, "Alice Corrected")
        self.assertContains(page_resp, "linkedin.com/profile/add")

        # Audit record exists
        audit = ProfileNameCorrectionAudit.objects.get(user=self.student_a)
        self.assertEqual(audit.old_name, "Alice Typo")
        self.assertEqual(audit.new_name, "Alice Corrected")
        self.assertEqual(audit.origin, "self_service")
        self.assertEqual(audit.status, ProfileNameCorrectionAudit.Status.COMPLETED)
        self.assertEqual(len(audit.certificates_reissued), 1)

        # Student B's profile and certificate are untouched
        self.assertEqual(
            LearnerProfile.objects.get(user=self.student_b).certificate_name,
            "Bob Untouched",
        )
        self.assertFalse(ProfileNameCorrectionAudit.objects.filter(user=self.student_b).exists())

    def test_backfill_command_promotes_legacy_enrollment_urls(self):
        legacy_url = "https://certificate.datatalks.club/ml-zoomcamp/2026/legacy123.pdf"
        Enrollment.objects.filter(pk=self.enrollment_a.pk).update(certificate_url=legacy_url)
        self.assertEqual(CBCertificate.objects.count(), 0)

        call_command("backfill_cb_certificates")

        cb_cert = CBCertificate.objects.get(enrollment__user=self.student_a)
        self.assertEqual(cb_cert.url, legacy_url)
        self.assertEqual(
            cb_certificate_for_address("ml-zoomcamp", 2026, "legacy123").pk,
            cb_cert.pk,
        )

    def test_reissue_failure_is_recorded_and_retryable(self):
        s3 = MagicMock()
        cf = MagicMock()

        def ok_post(url, json=None, headers=None, timeout=None):
            resp = MagicMock()
            resp.status_code = 200
            resp.content = b"PDF"
            return resp

        with patch("courses.services.certificates.requests.post", side_effect=ok_post):
            issue_certificates(
                self.cohort,
                enrollment_ids=[self.enrollment_a.pk],
                s3_client=s3,
                cloudfront_client=cf,
            )

        self.client.force_login(self.student_a)
        with patch(
            "courses.services.certificates.requests.post",
            side_effect=RuntimeError("Renderer down"),
        ):
            resp = self.client.post(
                reverse("coursework_name_correction"),
                {"profile_name": "Alice Retryable", "confirm": "1"},
            )
        self.assertEqual(resp.status_code, 302)
        item = CertificateReissueItem.objects.get(user=self.student_a)
        self.assertEqual(item.status, CertificateReissueItem.Status.FAILED)

        # Retry succeeds
        with (
            patch("courses.services.certificates.requests.post", side_effect=ok_post),
            patch("boto3.client", return_value=s3),
        ):
            retry_resp = self.client.post(reverse("coursework_name_correction_retry"))
        self.assertEqual(retry_resp.status_code, 302)
        item.refresh_from_db()
        self.assertEqual(item.status, CertificateReissueItem.Status.SUCCEEDED)

    def test_cloudfront_invalidation_failure_is_recorded_and_retryable(self):
        s3 = MagicMock()
        cf = MagicMock()

        def ok_post(url, json=None, headers=None, timeout=None):
            resp = MagicMock()
            resp.status_code = 200
            resp.content = b"PDF"
            return resp

        with patch("courses.services.certificates.requests.post", side_effect=ok_post):
            issue_certificates(
                self.cohort,
                enrollment_ids=[self.enrollment_a.pk],
                s3_client=s3,
                cloudfront_client=cf,
            )

        failing_cf = MagicMock()
        failing_cf.create_invalidation.side_effect = RuntimeError("CloudFront API error")

        def fake_boto3_fail(service, **kwargs):
            return s3 if service == "s3" else failing_cf

        self.client.force_login(self.student_a)
        with (
            patch("courses.services.certificates.requests.post", side_effect=ok_post),
            patch("boto3.client", side_effect=fake_boto3_fail),
        ):
            resp = self.client.post(
                reverse("coursework_name_correction"),
                {"profile_name": "Alice CF Retry", "confirm": "1"},
            )
        self.assertEqual(resp.status_code, 302)
        item = CertificateReissueItem.objects.get(user=self.student_a)
        self.assertEqual(item.status, CertificateReissueItem.Status.FAILED)
        self.assertIn("CloudFront invalidation failed", item.error)
        audit = ProfileNameCorrectionAudit.objects.get(user=self.student_a)
        self.assertEqual(audit.status, ProfileNameCorrectionAudit.Status.FAILED)

        working_cf = MagicMock()

        def fake_boto3_ok(service, **kwargs):
            return s3 if service == "s3" else working_cf

        with (
            patch("courses.services.certificates.requests.post", side_effect=ok_post),
            patch("boto3.client", side_effect=fake_boto3_ok),
        ):
            retry_resp = self.client.post(reverse("coursework_name_correction_retry"))
        self.assertEqual(retry_resp.status_code, 302)
        item.refresh_from_db()
        audit.refresh_from_db()
        self.assertEqual(item.status, CertificateReissueItem.Status.SUCCEEDED)
        self.assertEqual(audit.status, ProfileNameCorrectionAudit.Status.COMPLETED)
        working_cf.create_invalidation.assert_called_once()

    def test_cached_leaderboard_invalidated_and_updated_on_name_correction(self):
        from django.core.cache import cache

        from courses.views.course_leaderboard_data import (
            CurrentLeaderboardStudent,
            get_leaderboard_data,
        )

        cache.clear()
        Enrollment.objects.filter(pk=self.enrollment_a.pk).update(
            total_score=100,
            display_on_leaderboard=True,
            display_public_profile=True,
            certificate_name="Stale Enrollment Name",
        )
        self.enrollment_a.refresh_from_db()
        current_student = CurrentLeaderboardStudent(
            enrollment=self.enrollment_a,
            enrollment_id=self.enrollment_a.pk,
        )
        before_rows = get_leaderboard_data(self.cohort, current_student)
        before_names = {row["id"]: row["display_name"] for row in before_rows}
        self.assertEqual(before_names[self.enrollment_a.pk], "Alice Typo")

        self.client.force_login(self.student_a)
        resp = self.client.post(
            reverse("coursework_name_correction"),
            {"profile_name": "Alice Leaderboard New", "confirm": "1"},
        )
        self.assertEqual(resp.status_code, 302)

        after_rows = get_leaderboard_data(self.cohort, current_student)
        after_names = {row["id"]: row["display_name"] for row in after_rows}
        self.assertEqual(after_names[self.enrollment_a.pk], "Alice Leaderboard New")
        self.assertEqual(recipient_name(self.enrollment_a), "Alice Leaderboard New")
