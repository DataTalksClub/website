"""Certificate behaviours that had no test pinning them.

Four areas: issuing twice changes nothing a learner can see, a reissue lands on the certificate's
existing address, the renderer receives exactly the documented variables, and everything that
differs between two cohorts of one course comes from the cohort.

Only the outside world is faked: the Banner Generator HTTP call, S3 and CloudFront.
"""

import unittest
from datetime import UTC, date, datetime, timedelta
from typing import Any
from unittest.mock import MagicMock, patch

from community_base.coursework.certificate_reissue import correct_profile_name_and_reissue
from community_base.coursework.models import ProfileNameCorrectionAudit
from community_base.curriculum.models import Certificate as CBCertificate
from community_base.curriculum.models import Enrollment as CBEnrollment
from django.core.management import call_command
from django.test import TestCase, override_settings

from courses import certificate_pages
from courses.models.certificate import (
    AutomatedCertificateIssue,
    CertificateSigner,
    CertificateTemplate,
)
from courses.models.cohort import Cohort, Course, Enrollment, User
from courses.models.learner_profile import LearnerProfile
from courses.models.project import Project, ProjectSubmission
from courses.services import certificate_queue
from courses.services import certificates as svc
from courses.services.certificate_unification import (
    DTCertificateReissueBackend,
    backfill_cb_certificates,
    ensure_cb_certificate_for_enrollment,
)

RENDERER_URL = "https://renderer.invalid/render"
URL_BASE = "https://certificate.datatalks.club"
SPEC_KEYS = {
    "name",
    "course_name",
    "dates",
    "certificate_id",
    "certificate_url",
    "qr",
    "instructor_name",
    "instructor_title",
    "signature",
}
SIGNATURE = "data:image/png;base64,iVBORw0KGgo="
SIGNER_SPEC = {
    "instructor_name": "Ada Teacher",
    "instructor_title": "Instructor",
    "signature": SIGNATURE,
}


class Renderer:
    """Stands in for the Banner Generator and records every payload it was sent."""

    def __init__(self, fail_format: str = "") -> None:
        self.calls: list[dict[str, Any]] = []
        self.fail_format = fail_format

    def __call__(self, url: str, **kwargs: Any) -> MagicMock:
        self.calls.append({"url": url, **kwargs})
        payload = kwargs["json"]
        response = MagicMock()
        response.status_code = 400 if payload["format"] == self.fail_format else 200
        response.content = f"{payload['format']}:{payload['data']['name']}".encode()
        return response

    @property
    def payloads(self) -> list[dict[str, Any]]:
        return [call["json"] for call in self.calls]

    @property
    def specs(self) -> list[dict[str, Any]]:
        return [payload["data"] for payload in self.payloads]


def put_keys(s3: MagicMock) -> list[str]:
    return [call.kwargs["Key"] for call in s3.put_object.call_args_list]


@override_settings(
    BANNER_GENERATOR_URL=RENDERER_URL,
    BANNER_GENERATOR_TOKEN="render-token",
    CERTIFICATE_AWS_ACCESS_KEY_ID="test-key",
    CERTIFICATE_AWS_SECRET_ACCESS_KEY="test-secret",
)
class CertificateCoverageFixture(TestCase):
    course: Course
    template: CertificateTemplate
    cohort: Cohort
    project: Project
    earlier_cohort: Cohort
    earlier_project: Project

    @classmethod
    def setUpTestData(cls) -> None:
        cls.course = Course.objects.create(slug="crit-cert", title="Crit Cert Zoomcamp")
        cls.template = CertificateTemplate.objects.create(course=cls.course)
        cls.cohort, cls.project = cls._cohort(2026, datetime(2026, 11, 16, 23, tzinfo=UTC))
        cls.earlier_cohort, cls.earlier_project = cls._cohort(
            2025, datetime(2025, 2, 9, 12, tzinfo=UTC)
        )

    @classmethod
    def _cohort(cls, year: int, due: datetime) -> tuple[Cohort, Project]:
        cohort = Cohort.objects.create(
            course=cls.course,
            identifier=str(year),
            slug=f"crit-cert-{year}",
            title=f"Crit Cert Zoomcamp {year}",
            year=year,
            min_projects_to_pass=1,
        )
        CertificateSigner.objects.create(
            cohort=cohort,
            instructor_name="Ada Teacher",
            instructor_title="Instructor",
            signature_image=SIGNATURE,
        )
        return cohort, cls._project(cohort, "capstone", due)

    @staticmethod
    def _project(cohort: Cohort, slug: str, due: datetime) -> Project:
        return Project.objects.create(
            course=cohort,
            slug=slug,
            title=slug,
            submission_due_date=due,
            peer_review_due_date=due + timedelta(days=7),
        )

    def user(self, email: str, **fields: Any) -> Any:
        return User.objects.create_user(username=email, email=email, **fields)

    def enroll(
        self,
        user: Any,
        cohort: Cohort | None = None,
        *,
        project: Project | None = None,
        passed: bool = True,
        **fields: Any,
    ) -> Enrollment:
        cohort = cohort or self.cohort
        enrollment = Enrollment.objects.create(student=user, course=cohort, **fields)
        self.submit(enrollment, project or Project.objects.filter(course=cohort).first(), passed)
        return enrollment

    @staticmethod
    def submit(enrollment: Enrollment, project: Project | None, passed: bool = True) -> None:
        assert project is not None
        ProjectSubmission.objects.create(
            project=project,
            student=enrollment.student,
            enrollment=enrollment,
            github_link="https://github.com/x/y",
            passed=passed,
        )

    def graduate(self, email: str = "ada@example.com", **fields: Any) -> Enrollment:
        return self.enroll(self.user(email), certificate_name="Ada Lovelace", **fields)

    def issue(
        self, cohort: Cohort | None = None, **kwargs: Any
    ) -> tuple[list[dict], Renderer, MagicMock]:
        renderer, s3 = Renderer(), MagicMock()
        with patch.object(svc.requests, "post", side_effect=renderer):
            issued = svc.issue_certificates(cohort or self.cohort, s3_client=s3, **kwargs)
        return issued, renderer, s3

    def issue_queued(self, cloudfront: MagicMock | None = None) -> tuple[int, Renderer, MagicMock]:
        renderer, s3 = Renderer(), MagicMock()
        with (
            patch.object(svc.requests, "post", side_effect=renderer),
            patch.object(certificate_queue, "_s3_client", return_value=s3),
            patch.object(svc, "_cloudfront_client", return_value=cloudfront or MagicMock()),
            patch.object(certificate_queue, "_start_job"),
        ):
            certificate_queue.queue_certificates(self.project)
            issued = certificate_queue.issue_chunk(self.project)
        return issued, renderer, s3

    def url_for(self, email: str, year: int = 2026) -> str:
        return f"{URL_BASE}/crit-cert/{year}/{svc.certificate_hash(email)}.pdf"


class IssuanceIdempotencyTests(CertificateCoverageFixture):
    def test_issuing_twice_keeps_the_url_the_files_and_the_one_unified_record(self) -> None:
        enrollment = self.graduate()
        first, _, first_s3 = self.issue()
        record = CBCertificate.objects.get()
        with patch("community_base.coursework.certificates.hooks.certificate_issued") as hook:
            second, _, second_s3 = self.issue()

        self.assertEqual(first, second)
        self.assertEqual(
            first,
            [
                {
                    "enrollment_id": enrollment.pk,
                    "name": "Ada Lovelace",
                    "url": self.url_for("ada@example.com"),
                }
            ],
        )
        cert_id = svc.certificate_hash("ada@example.com")
        keys = [f"crit-cert/2026/{cert_id}.pdf", f"crit-cert/2026/{cert_id}.png"]
        self.assertEqual(put_keys(first_s3), keys)
        self.assertEqual(put_keys(second_s3), keys)
        enrollment.refresh_from_db()
        self.assertEqual(enrollment.certificate_url, self.url_for("ada@example.com"))
        again = CBCertificate.objects.get()
        self.assertEqual(again.pk, record.pk)
        self.assertEqual(again.url, enrollment.certificate_url)
        self.assertEqual(again.hash, cert_id)
        self.assertEqual(again.issued_at, record.issued_at)
        self.assertEqual(CBEnrollment.objects.filter(user=enrollment.student).count(), 1)
        # The "certificate issued" notification point fires for a new URL only.
        hook.assert_not_called()

    def test_first_issue_fires_the_issued_hook_once(self) -> None:
        self.graduate()
        with patch("community_base.coursework.certificates.hooks.certificate_issued") as hook:
            self.issue()
        hook.assert_called_once()
        self.assertEqual(hook.call_args.kwargs["certificate"], CBCertificate.objects.get())

    def test_manual_issue_never_enters_the_notice_ledger(self) -> None:
        self.graduate()
        self.issue()
        self.issue()
        self.assertFalse(AutomatedCertificateIssue.objects.exists())

    def test_manual_reissue_after_a_scheduled_issue_leaves_the_notice_ledger_alone(self) -> None:
        enrollment = self.graduate()
        self.issue_queued()
        ledger = AutomatedCertificateIssue.objects.get()
        self.assertEqual(ledger.enrollment_id, enrollment.pk)
        self.assertEqual(ledger.project_id, self.project.pk)
        self.assertEqual(ledger.certificate_url, self.url_for("ada@example.com"))

        _, _, s3 = self.issue()
        self.assertEqual(len(put_keys(s3)), 2)
        after = AutomatedCertificateIssue.objects.get()
        self.assertEqual(
            (after.pk, after.project_id, after.certificate_url),
            (ledger.pk, ledger.project_id, ledger.certificate_url),
        )

    def test_scheduled_issue_of_an_issued_certificate_renders_and_invalidates_nothing(
        self,
    ) -> None:
        CertificateTemplate.objects.filter(pk=self.template.pk).update(
            cloudfront_distribution_id="EDIST"
        )
        self.graduate()
        cloudfront = MagicMock()
        self.issue_queued(cloudfront)
        cloudfront.create_invalidation.assert_called_once()
        cloudfront.reset_mock()

        issued, renderer, s3 = self.issue_queued(cloudfront)
        self.assertEqual(issued, 0)
        self.assertEqual(renderer.calls, [])
        s3.put_object.assert_not_called()
        cloudfront.create_invalidation.assert_not_called()
        self.assertEqual(AutomatedCertificateIssue.objects.count(), 1)

    def test_manual_issue_that_fails_half_way_records_nothing_and_stops(self) -> None:
        first = self.graduate("first@example.com")
        second = self.graduate("second@example.com")
        renderer, s3 = Renderer(fail_format="png"), MagicMock()
        with (
            patch.object(svc.requests, "post", side_effect=renderer),
            self.assertRaises(svc.CertificateError) as caught,
        ):
            svc.issue_certificates(self.cohort, s3_client=s3)

        self.assertEqual(caught.exception.code, "renderer_error")
        # The PDF was already uploaded; the URL is recorded only once both files are published.
        self.assertEqual(
            put_keys(s3), [f"crit-cert/2026/{svc.certificate_hash('first@example.com')}.pdf"]
        )
        for enrollment in (first, second):
            enrollment.refresh_from_db()
            self.assertIsNone(enrollment.certificate_url)
        self.assertFalse(CBCertificate.objects.exists())
        self.assertEqual([spec["name"] for spec in renderer.specs], ["Ada Lovelace"] * 2)

    def test_enrollment_ids_issue_only_the_selected_graduates(self) -> None:
        chosen = self.graduate("chosen@example.com")
        other = self.graduate("other@example.com")
        issued, _, s3 = self.issue(enrollment_ids=[chosen.pk])
        self.assertEqual([row["enrollment_id"] for row in issued], [chosen.pk])
        self.assertEqual(len(put_keys(s3)), 2)
        other.refresh_from_db()
        self.assertIsNone(other.certificate_url)
        self.assertEqual(CBCertificate.objects.count(), 1)

    def test_issue_service_rejects_malformed_enrollment_ids_before_issuing(self) -> None:
        enrollment = self.graduate()
        for ids in ("12", [str(enrollment.pk)], [1.5]):
            with self.subTest(ids=ids), patch.object(svc.requests, "post") as post:
                with self.assertRaises(svc.CertificateError) as caught:
                    svc.issue_service(
                        {"confirm": self.cohort.slug, "enrollment_ids": ids},
                        cohort_slug=self.cohort.slug,
                    )
                self.assertEqual(caught.exception.code, "bad_enrollment_ids")
                post.assert_not_called()
        enrollment.refresh_from_db()
        self.assertIsNone(enrollment.certificate_url)

    def test_backfill_twice_creates_one_record_per_certificate(self) -> None:
        enrollment = self.graduate()
        legacy = f"{URL_BASE}/crit-cert/2026/legacy123.pdf"
        Enrollment.objects.filter(pk=enrollment.pk).update(certificate_url=legacy)
        self.assertEqual(backfill_cb_certificates(), 1)
        record = CBCertificate.objects.get()
        self.assertEqual(backfill_cb_certificates(), 0)
        call_command("backfill_cb_certificates")
        self.assertEqual(CBCertificate.objects.get().pk, record.pk)
        self.assertEqual(record.url, legacy)
        # A backfilled record carries no hash: the address is read from the URL instead.
        self.assertEqual(record.hash, "")

    def test_enrollment_without_a_url_gets_no_unified_record(self) -> None:
        blank = self.graduate("blank@example.com", certificate_url="   ")
        missing = self.graduate("missing@example.com")
        self.assertIsNone(ensure_cb_certificate_for_enrollment(blank))
        self.assertIsNone(ensure_cb_certificate_for_enrollment(missing))
        self.assertEqual(backfill_cb_certificates(), 0)
        self.assertFalse(CBCertificate.objects.exists())
        self.assertFalse(CBEnrollment.objects.exists())


class ReissueAtTheSameUrlTests(CertificateCoverageFixture):
    def reissue(
        self, record: CBCertificate, name: str, cloudfront: MagicMock | None = None
    ) -> tuple[str, Renderer, MagicMock]:
        renderer, s3 = Renderer(), MagicMock()
        with patch.object(svc.requests, "post", side_effect=renderer):
            url = DTCertificateReissueBackend().reissue_certificate(
                record, new_name=name, s3_client=s3, cloudfront_client=cloudfront
            )
        return url, renderer, s3

    def test_reissue_overwrites_the_same_objects_and_changes_no_row(self) -> None:
        enrollment = self.graduate()
        _, _, issued_s3 = self.issue()
        record = CBCertificate.objects.get()
        url, renderer, s3 = self.reissue(record, "  Ada King  ")

        self.assertEqual(url, self.url_for("ada@example.com"))
        self.assertEqual(put_keys(s3), put_keys(issued_s3))
        for call, content_type in zip(
            s3.put_object.call_args_list, ("application/pdf", "image/png"), strict=True
        ):
            self.assertEqual(call.kwargs["Bucket"], "certificate.datatalks.club")
            self.assertEqual(call.kwargs["ContentType"], content_type)
            self.assertEqual(call.kwargs["CacheControl"], svc.CERT_CACHE_CONTROL)
        self.assertEqual([spec["name"] for spec in renderer.specs], ["Ada King"] * 2)
        for spec in renderer.specs:
            self.assertEqual(set(spec), SPEC_KEYS)
            self.assertEqual(spec["certificate_url"], url)
            self.assertEqual(
                spec["qr"], svc.qr_data_uri(certificate_pages.certificate_page_url(url))
            )
        enrollment.refresh_from_db()
        self.assertEqual(enrollment.certificate_url, url)
        after = CBCertificate.objects.get()
        self.assertEqual((after.pk, after.url, after.hash), (record.pk, record.url, record.hash))
        self.assertEqual(after.issued_at, record.issued_at)
        self.assertFalse(AutomatedCertificateIssue.objects.exists())

    def test_reissue_of_a_legacy_certificate_keeps_the_legacy_identifier(self) -> None:
        # The legacy pipeline's file name is not always sha1(email + "_") of today's email.
        enrollment = self.graduate()
        legacy = f"{URL_BASE}/crit-cert/2026/0ldlegacyid.pdf"
        Enrollment.objects.filter(pk=enrollment.pk).update(certificate_url=legacy)
        backfill_cb_certificates()
        url, renderer, s3 = self.reissue(CBCertificate.objects.get(), "Ada King")

        self.assertEqual(url, legacy)
        self.assertEqual(
            put_keys(s3), ["crit-cert/2026/0ldlegacyid.pdf", "crit-cert/2026/0ldlegacyid.png"]
        )
        for spec in renderer.specs:
            self.assertEqual(spec["certificate_id"], "0ldleg")
            self.assertEqual(spec["certificate_url"], legacy)
            self.assertEqual(
                spec["qr"], svc.qr_data_uri(certificate_pages.certificate_page_url(legacy))
            )
        enrollment.refresh_from_db()
        self.assertEqual(enrollment.certificate_url, legacy)

    def test_reissue_without_a_distribution_publishes_and_skips_the_cdn(self) -> None:
        self.graduate()
        self.issue()
        cloudfront = MagicMock()
        url, _, s3 = self.reissue(CBCertificate.objects.get(), "Ada King", cloudfront)
        self.assertEqual(url, self.url_for("ada@example.com"))
        self.assertEqual(len(put_keys(s3)), 2)
        cloudfront.create_invalidation.assert_not_called()

    def test_reissue_of_a_record_no_enrollment_points_at_publishes_nothing(self) -> None:
        enrollment = self.graduate()
        self.issue()
        record = CBCertificate.objects.get()
        Enrollment.objects.filter(pk=enrollment.pk).update(
            certificate_url=f"{URL_BASE}/crit-cert/2026/moved.pdf"
        )
        renderer, s3 = Renderer(), MagicMock()
        with (
            patch.object(svc.requests, "post", side_effect=renderer),
            self.assertRaisesMessage(RuntimeError, "No DTC enrollment matches certificate"),
        ):
            DTCertificateReissueBackend().reissue_certificate(
                record, new_name="Ada King", s3_client=s3
            )
        self.assertEqual(renderer.calls, [])
        s3.put_object.assert_not_called()

    def test_name_correction_reissues_every_cohort_certificate_at_its_own_url(self) -> None:
        learner = self.user("ada@example.com")
        LearnerProfile.objects.create(user=learner, certificate_name="Ada Typo")
        current = self.enroll(learner)
        earlier = self.enroll(learner, self.earlier_cohort)
        self.issue()
        self.issue(self.earlier_cohort)
        urls = {self.url_for("ada@example.com", 2025), self.url_for("ada@example.com", 2026)}
        records = {record.url: record.pk for record in CBCertificate.objects.all()}
        self.assertEqual(set(records), urls)

        renderer, s3 = Renderer(), MagicMock()
        with (
            patch.object(svc.requests, "post", side_effect=renderer),
            patch("boto3.client", return_value=s3),
        ):
            result = correct_profile_name_and_reissue(user=learner, new_name="Ada Lovelace")

        self.assertEqual((result.succeeded_count, result.failed_count), (2, 0))
        self.assertEqual(result.audit.status, ProfileNameCorrectionAudit.Status.COMPLETED)
        self.assertEqual({item["url"] for item in result.audit.certificates_reissued}, urls)
        cert_id = svc.certificate_hash("ada@example.com")
        self.assertEqual(
            sorted(put_keys(s3)),
            [
                f"crit-cert/2025/{cert_id}.pdf",
                f"crit-cert/2025/{cert_id}.png",
                f"crit-cert/2026/{cert_id}.pdf",
                f"crit-cert/2026/{cert_id}.png",
            ],
        )
        self.assertEqual({spec["name"] for spec in renderer.specs}, {"Ada Lovelace"})
        # Each cohort's certificate keeps that cohort's own date and course line.
        self.assertEqual(
            {(spec["course_name"], spec["dates"]) for spec in renderer.specs},
            {
                ("Crit Cert Zoomcamp 2025", "9 February 2025"),
                ("Crit Cert Zoomcamp 2026", "17 November 2026"),
            },
        )
        for enrollment in (current, earlier):
            enrollment.refresh_from_db()
        self.assertEqual({current.certificate_url, earlier.certificate_url}, urls)
        self.assertEqual({record.url: record.pk for record in CBCertificate.objects.all()}, records)
        self.assertEqual(
            certificate_pages.enrollment_for_address("crit-cert", 2025, cert_id), earlier
        )
        self.assertEqual(
            certificate_pages.enrollment_for_address("crit-cert", 2026, cert_id), current
        )

    @unittest.expectedFailure
    def test_reissue_replaces_the_file_the_existing_url_points_at(self) -> None:
        # BUG evidence (courses/services/certificate_unification.py, reissue_certificate):
        # the identifier is read from the stored URL but the S3 key and the QR code are rebuilt
        # from the cohort (course slug, Cohort.year, template url_base).  When the stored URL was
        # published under another year, the reissue uploads to a different object, returns the
        # old URL as reissued, and prints a QR code for an address nobody was given.  The
        # corrected name never reaches the link the learner holds.
        enrollment = self.graduate()
        stored = f"{URL_BASE}/crit-cert/2024/0ldlegacyid.pdf"
        Enrollment.objects.filter(pk=enrollment.pk).update(certificate_url=stored)
        backfill_cb_certificates()
        url, renderer, s3 = self.reissue(CBCertificate.objects.get(), "Ada King")
        self.assertEqual(url, stored)
        self.assertEqual(
            put_keys(s3), ["crit-cert/2024/0ldlegacyid.pdf", "crit-cert/2024/0ldlegacyid.png"]
        )
        self.assertEqual(
            renderer.specs[0]["qr"], svc.qr_data_uri(certificate_pages.certificate_page_url(stored))
        )


class TemplateRenderingInputTests(CertificateCoverageFixture):
    def test_issue_sends_the_renderer_exactly_the_documented_variables(self) -> None:
        self.graduate()
        _, renderer, _ = self.issue()
        url = self.url_for("ada@example.com")
        spec = {
            "name": "Ada Lovelace",
            "course_name": "Crit Cert Zoomcamp 2026",
            "dates": "17 November 2026",
            "certificate_id": svc.certificate_hash("ada@example.com")[:6],
            "certificate_url": url,
            "qr": svc.qr_data_uri(certificate_pages.certificate_page_url(url)),
            **SIGNER_SPEC,
        }
        self.assertEqual(
            renderer.payloads,
            [
                {
                    "template": "dtc-cohort-certificate",
                    "size": "zoomcamp-certificate",
                    "width": 1920,
                    "height": 1080,
                    "format": fmt,
                    "data": spec,
                }
                for fmt in ("pdf", "png")
            ],
        )
        for call in renderer.calls:
            self.assertEqual(call["url"], RENDERER_URL)
            self.assertEqual(call["headers"], {"Authorization": "Bearer render-token"})
            self.assertEqual(call["timeout"], 90.0)

    @override_settings(BANNER_GENERATOR_TOKEN="")
    def test_renderer_call_without_a_token_sends_no_authorization_header(self) -> None:
        renderer = Renderer()
        with patch.object(svc.requests, "post", side_effect=renderer):
            svc.preview_certificate(self.cohort, "Rick Astley")
        self.assertEqual(renderer.calls[0]["headers"], {})

    def test_course_template_choice_reaches_the_renderer_the_bucket_and_the_url(self) -> None:
        CertificateTemplate.objects.filter(pk=self.template.pk).update(
            banner_template="other-certificate",
            banner_size="other-size",
            url_base="https://certs.example.org",
            s3_bucket="other-bucket",
        )
        enrollment = self.graduate()
        issued, renderer, s3 = self.issue()
        cert_id = svc.certificate_hash("ada@example.com")
        url = f"https://certs.example.org/crit-cert/2026/{cert_id}.pdf"
        self.assertEqual(issued[0]["url"], url)
        for payload in renderer.payloads:
            self.assertEqual(
                (payload["template"], payload["size"]), ("other-certificate", "other-size")
            )
            self.assertEqual(payload["data"]["certificate_url"], url)
            self.assertEqual(
                payload["data"]["qr"], svc.qr_data_uri(certificate_pages.certificate_page_url(url))
            )
        self.assertEqual(
            {call.kwargs["Bucket"] for call in s3.put_object.call_args_list}, {"other-bucket"}
        )
        enrollment.refresh_from_db()
        self.assertEqual(enrollment.certificate_url, url)
        self.assertEqual(
            certificate_pages.certificate_page_path(url), f"/certificates/crit-cert/2026/{cert_id}"
        )

    def test_printed_name_falls_back_profile_then_account_then_enrollment(self) -> None:
        cases = (
            ("profile", "Profile Name", "Account", "Name", "Enrollment Name", "Profile Name"),
            ("blank-profile", "   ", "Account", "Name", "Enrollment Name", "Account Name"),
            ("account", None, "Account", "Name", "Enrollment Name", "Account Name"),
            ("enrollment", None, "", "", "  Enrollment Name ", "Enrollment Name"),
            ("display", None, "", "", "   ", ""),
        )
        expected = {}
        for key, profile, first, last, enrollment_name, name in cases:
            learner = self.user(f"{key}@example.com", first_name=first, last_name=last)
            if profile is not None:
                LearnerProfile.objects.create(user=learner, certificate_name=profile)
            enrollment = self.enroll(
                learner, certificate_name=enrollment_name, display_name="Leaderboard Alias"
            )
            expected[enrollment.pk] = name
        people = svc.graduates(self.cohort)
        self.assertEqual({person.enrollment_id: person.name for person in people}, expected)
        # The public page prints the same name the certificate carries.
        for enrollment in Enrollment.objects.filter(pk__in=expected):
            with self.subTest(email=enrollment.student.email):
                self.assertEqual(
                    certificate_pages.recipient_name(enrollment), expected[enrollment.pk]
                )

    def test_preview_inputs_never_look_issued_and_bad_input_is_refused(self) -> None:
        renderer = Renderer()
        with patch.object(svc.requests, "post", side_effect=renderer):
            svc.preview_certificate(self.cohort, "  Rick Astley ", "png")
            for name, fmt, code in (("   ", "pdf", "name_required"), ("Rick", "svg", "bad_format")):
                with self.subTest(code=code), self.assertRaises(svc.CertificateError) as caught:
                    svc.preview_certificate(self.cohort, name, fmt)
                self.assertEqual(caught.exception.code, code)
        self.assertEqual(len(renderer.calls), 1)
        payload = renderer.payloads[0]
        self.assertEqual(payload["format"], "png")
        self.assertEqual(
            payload["data"],
            {
                "name": "Rick Astley",
                "course_name": "Crit Cert Zoomcamp 2026",
                "dates": "17 November 2026",
                "certificate_id": "previe",
                "certificate_url": svc.PREVIEW_URL,
                "qr": svc.qr_data_uri(svc.PREVIEW_URL),
                **SIGNER_SPEC,
            },
        )

    def test_missing_template_or_date_is_a_named_error_before_any_render(self) -> None:
        bare_course = Course.objects.create(slug="bare", title="Bare")
        untemplated = Cohort.objects.create(
            course=bare_course, slug="bare-2026", identifier="2026", title="Bare 2026", year=2026
        )
        undated = Cohort.objects.create(
            course=self.course,
            slug="crit-cert-2027",
            identifier="2027",
            title="Crit Cert Zoomcamp 2027",
            year=2027,
        )
        unsigned = Cohort.objects.create(
            course=self.course,
            slug="crit-cert-2028",
            identifier="2028",
            title="Crit Cert Zoomcamp 2028",
            year=2028,
        )
        self._project(unsigned, "capstone", datetime(2028, 2, 9, 12, tzinfo=UTC))
        CertificateSigner.objects.create(
            cohort=undated,
            instructor_name="Ada Teacher",
            instructor_title="Instructor",
            signature_image=SIGNATURE,
        )
        with patch.object(svc.requests, "post") as post:
            for cohort, code, status in (
                (untemplated, "no_certificate_template", 404),
                (undated, "no_project_deadline", 400),
                (unsigned, "certificate_signer_not_configured", 409),
            ):
                with self.subTest(code=code), self.assertRaises(svc.CertificateError) as caught:
                    svc.preview_certificate(cohort, "Rick Astley")
                self.assertEqual((caught.exception.code, caught.exception.status), (code, status))
            with self.assertRaises(svc.CertificateError) as caught:
                svc.issue_service({"confirm": "bare-2026"}, cohort_slug="bare-2026")
            self.assertEqual(caught.exception.code, "no_certificate_template")
            with self.assertRaises(svc.CertificateError) as caught:
                svc.issue_service({}, cohort_slug="nope")
            self.assertEqual(
                (caught.exception.code, caught.exception.status), ("unknown_cohort", 404)
            )
        post.assert_not_called()


class PerCohortFieldTests(CertificateCoverageFixture):
    def test_one_learner_in_two_cohorts_gets_two_certificates_from_cohort_fields(self) -> None:
        learner = self.user("ada@example.com", first_name="Ada", last_name="Lovelace")
        current = self.enroll(learner)
        earlier = self.enroll(learner, self.earlier_cohort)
        Cohort.objects.filter(pk=self.earlier_cohort.pk).update(
            certificate_course_name="  Crit Cert Bootcamp  ", certificate_date=date(2025, 3, 1)
        )
        self.earlier_cohort.refresh_from_db()

        _, earlier_renderer, earlier_s3 = self.issue(self.earlier_cohort)
        earlier.refresh_from_db()
        current.refresh_from_db()
        self.assertEqual(earlier.certificate_url, self.url_for("ada@example.com", 2025))
        self.assertIsNone(current.certificate_url)

        _, renderer, s3 = self.issue()
        earlier.refresh_from_db()
        current.refresh_from_db()
        cert_id = svc.certificate_hash("ada@example.com")
        # Same learner identifier, the cohort year keeps the two addresses apart.
        self.assertEqual(earlier.certificate_url, f"{URL_BASE}/crit-cert/2025/{cert_id}.pdf")
        self.assertEqual(current.certificate_url, f"{URL_BASE}/crit-cert/2026/{cert_id}.pdf")
        self.assertEqual(put_keys(earlier_s3)[0], f"crit-cert/2025/{cert_id}.pdf")
        self.assertEqual(put_keys(s3)[0], f"crit-cert/2026/{cert_id}.pdf")
        self.assertEqual(
            (earlier_renderer.specs[0]["course_name"], earlier_renderer.specs[0]["dates"]),
            ("Crit Cert Bootcamp", "1 March 2025"),
        )
        self.assertEqual(
            (renderer.specs[0]["course_name"], renderer.specs[0]["dates"]),
            ("Crit Cert Zoomcamp 2026", "17 November 2026"),
        )
        # Both cohorts render with the one course template.
        self.assertEqual(
            {payload["template"] for payload in earlier_renderer.payloads + renderer.payloads},
            {"dtc-cohort-certificate"},
        )
        records = CBCertificate.objects.filter(enrollment__user=learner)
        self.assertEqual(
            {record.enrollment.cohort.slug: record.url for record in records},
            {"2025": earlier.certificate_url, "2026": current.certificate_url},
        )

    def test_blank_course_name_override_prints_the_cohort_title(self) -> None:
        self.cohort.certificate_course_name = "   "
        self.assertEqual(svc.certificate_course_name(self.cohort), "Crit Cert Zoomcamp 2026")
        self.cohort.certificate_course_name = "  Padded Name "
        self.assertEqual(svc.certificate_course_name(self.cohort), "Padded Name")

    def test_printed_date_follows_template_timezone_and_cohort_override(self) -> None:
        # 2026-11-16 23:00 UTC: 17 November in Berlin, still the 16th in Los Angeles.
        self.assertEqual(svc.certificate_date(self.cohort, self.template), "17 November 2026")
        self.template.date_timezone = "America/Los_Angeles"
        self.assertEqual(svc.certificate_date(self.cohort, self.template), "16 November 2026")
        # The day carries no leading zero.
        self.assertEqual(
            svc.certificate_date(self.earlier_cohort, self.template), "9 February 2025"
        )
        undated = Cohort.objects.create(
            course=self.course,
            slug="crit-cert-2027",
            identifier="2027",
            title="Crit Cert Zoomcamp 2027",
            year=2027,
            certificate_date=date(2027, 1, 5),
        )
        # An operator date needs no project at all.
        self.assertEqual(svc.certificate_date(undated, self.template), "5 January 2027")

    def test_graduation_threshold_is_the_cohorts_own(self) -> None:
        second_project = self._project(self.cohort, "second", datetime(2026, 11, 1, tzinfo=UTC))
        one_pass = self.enroll(self.user("one@example.com"))
        two_pass = self.enroll(self.user("two@example.com"))
        self.submit(two_pass, second_project)
        failed = self.enroll(self.user("failed@example.com"), passed=False)
        earlier = self.enroll(self.user("earlier@example.com"), self.earlier_cohort)

        def graduate_ids(cohort: Cohort, threshold: int) -> set[int]:
            cohort.min_projects_to_pass = threshold
            return {person.enrollment_id for person in svc.graduates(cohort)}

        self.assertEqual(graduate_ids(self.cohort, 1), {one_pass.pk, two_pass.pk})
        self.assertEqual(graduate_ids(self.cohort, 2), {two_pass.pk})
        # A threshold of zero still needs one passed project: nobody graduates on enrolling.
        self.assertEqual(graduate_ids(self.cohort, 0), {one_pass.pk, two_pass.pk})
        self.assertNotIn(failed.pk, graduate_ids(self.cohort, 0))
        self.assertEqual(graduate_ids(self.earlier_cohort, 1), {earlier.pk})

    def test_list_reports_each_cohorts_own_date_and_graduate_count(self) -> None:
        self.graduate()
        Cohort.objects.create(
            course=self.course,
            slug="crit-cert-2027",
            identifier="2027",
            title="Crit Cert Zoomcamp 2027",
            year=2027,
        )
        bare_course = Course.objects.create(slug="bare", title="Bare")
        Cohort.objects.create(
            course=bare_course, slug="bare-2026", identifier="2026", title="Bare 2026", year=2026
        )
        items = [item for item in svc.list_service({})["items"]]
        self.assertEqual(
            [(item["cohort"], item["date"], item["graduate_count"]) for item in items],
            [
                ("crit-cert-2027", None, 0),
                ("crit-cert-2026", "17 November 2026", 1),
                ("crit-cert-2025", "9 February 2025", 0),
            ],
        )
