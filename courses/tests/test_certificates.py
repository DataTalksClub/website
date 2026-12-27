import io
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, patch

from django.contrib.auth.models import Permission
from django.test import TestCase, override_settings
from PIL import Image, ImageDraw
from pypdf import PdfReader
from pypdf.generic import DictionaryObject
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen.canvas import Canvas

from core.mail_context import site_url
from core.models import AuditEvent
from courses.models.certificate import CertificateSigner, CertificateTemplate
from courses.models.cohort import Cohort, Course, Enrollment, User
from courses.models.project import Project, ProjectSubmission
from courses.services import certificates as svc

RENDER = override_settings(
    BANNER_GENERATOR_URL="https://renderer.invalid/", BANNER_GENERATOR_TOKEN="t"
)


def _response(content=b"%PDF-1.7 fake", status=200):
    response = MagicMock()
    response.status_code = status
    response.content = content
    return response


class CertificateFixture(TestCase):
    course: Course
    cohort: Cohort
    graduate: Enrollment

    @classmethod
    def setUpTestData(cls):
        cls.course = Course.objects.create(slug="ai-dev-tools", title="AI Dev Tools Zoomcamp")
        cls.cohort = Cohort.objects.create(
            course=cls.course,
            identifier="2026",
            slug="ai-dev-tools-2026",
            title="AI Dev Tools Zoomcamp 2026",
            year=2026,
            min_projects_to_pass=1,
        )
        CertificateTemplate.objects.create(course=cls.course)
        CertificateSigner.objects.create(
            cohort=cls.cohort,
            instructor_name="Ada Teacher",
            instructor_title="Instructor",
            signature_image="data:image/png;base64,iVBORw0KGgo=",
        )
        projects = []
        for slug, due in (
            ("project1", datetime(2026, 10, 26, 23, tzinfo=UTC)),
            ("project2", datetime(2026, 11, 16, 23, tzinfo=UTC)),
        ):
            projects.append(
                Project.objects.create(
                    course=cls.cohort,
                    slug=slug,
                    title=slug,
                    submission_due_date=due,
                    peer_review_due_date=due + timedelta(days=8),
                    evaluation_criteria=[{"id": 1}],
                )
            )
        cls.graduate = cls._enroll("grad@example.com", "Ada Lovelace", projects[0], passed=True)
        cls._enroll("fail@example.com", "Not Passed", projects[0], passed=False)

    @classmethod
    def _enroll(cls, email, name, project, *, passed):
        user = User.objects.create_user(username=email, email=email)
        enrollment = Enrollment.objects.create(
            student=user, course=cls.cohort, certificate_name=name
        )
        ProjectSubmission.objects.create(
            project=project,
            student=user,
            enrollment=enrollment,
            github_link="https://github.com/x/y",
            commit_id="abc",
            passed=passed,
        )
        return enrollment


class CertificateServiceTests(CertificateFixture):
    @RENDER
    def test_large_pdf_render_keeps_selectable_text_and_the_id_link(self):
        texture = Image.effect_noise((1920, 1080), 24).convert("RGBA")
        texture.putalpha(26)
        raw = io.BytesIO()
        document = Canvas(raw, pagesize=(1440, 810))
        document.drawImage(ImageReader(texture), 0, 0, width=1440, height=810, mask="auto")
        document.drawString(40, 100, "Ada Lovelace")
        url = "https://certificate.datatalks.club/test/2026/example.pdf"
        document.linkURL(url, (40, 40, 100, 60))
        document.save()
        before = raw.getvalue()
        self.assertGreater(len(before), 250_000)

        with patch.object(svc.requests, "post", return_value=_response(before)):
            compact = svc.render(svc.get_template(self.cohort), "pdf", {})

        self.assertLessEqual(len(compact), 250_000)
        page = PdfReader(io.BytesIO(compact)).pages[0]
        self.assertIn("Ada Lovelace", page.extract_text())
        assert page.annotations
        link = page.annotations[0].get_object()
        assert isinstance(link, DictionaryObject)
        action = link["/A"]
        assert isinstance(action, DictionaryObject)
        self.assertEqual(action["/URI"], url)
        self.assertEqual(tuple(page.mediabox), (0, 0, 1440, 810))

    @RENDER
    def test_large_png_render_stays_a_png_at_preview_resolution(self):
        preview = Image.new("RGB", (1920, 1080), "white")
        ImageDraw.Draw(preview).rectangle((200, 200, 1200, 500), fill="#2056a2")
        raw = io.BytesIO()
        preview.save(raw, "PNG", compress_level=0)

        with patch.object(svc.requests, "post", return_value=_response(raw.getvalue())):
            compact = svc.render(svc.get_template(self.cohort), "png", {})

        self.assertLessEqual(len(compact), 300_000)
        with Image.open(io.BytesIO(compact)) as image:
            self.assertEqual(image.format, "PNG")
            self.assertEqual(image.size, (1200, 675))
            self.assertEqual(image.convert("RGB").getpixel((600, 200)), (32, 86, 162))

    def test_date_is_last_project_deadline_in_template_timezone(self):
        # 2026-11-16 23:00 UTC is already 17 November in Berlin.
        self.assertEqual(
            svc.certificate_date(self.cohort, svc.get_template(self.cohort)), "17 November 2026"
        )

    def test_graduates_are_only_those_who_passed(self):
        people = svc.graduates(self.cohort)
        self.assertEqual([p.name for p in people], ["Ada Lovelace"])
        # Legacy scheme: sha1(email + "_")
        self.assertEqual(people[0].certificate_id, svc.certificate_hash("grad@example.com"))

    @RENDER
    def test_preview_posts_template_size_and_date_and_publishes_nothing(self):
        with patch.object(svc.requests, "post", return_value=_response()) as post:
            content = svc.preview_certificate(self.cohort, "Rick Astley")
        self.assertEqual(content, b"%PDF-1.7 fake")
        payload = post.call_args.kwargs["json"]
        self.assertEqual(payload["template"], "dtc-cohort-certificate")
        self.assertEqual((payload["width"], payload["height"]), (1920, 1080))
        self.assertEqual(payload["data"]["name"], "Rick Astley")
        self.assertEqual(payload["data"]["dates"], "17 November 2026")
        self.assertEqual(payload["data"]["certificate_url"], svc.PREVIEW_URL)
        self.assertTrue(payload["data"]["qr"].startswith("data:image/svg+xml;base64,"))
        self.assertEqual(post.call_args.kwargs["headers"], {"Authorization": "Bearer t"})
        self.assertFalse(Enrollment.objects.exclude(certificate_url=None).exists())

    def test_preview_without_renderer_config_is_a_clear_error(self):
        with self.assertRaises(svc.CertificateError) as caught:
            svc.preview_certificate(self.cohort, "Rick Astley")
        self.assertEqual(caught.exception.code, "renderer_not_configured")

    @RENDER
    def test_renderer_failure_is_reported(self):
        with patch.object(svc.requests, "post", return_value=_response(b"x", 500)):
            with self.assertRaises(svc.CertificateError) as caught:
                svc.preview_certificate(self.cohort, "Rick Astley")
        self.assertEqual(caught.exception.code, "renderer_error")

    @RENDER
    @override_settings(CERTIFICATE_AWS_ACCESS_KEY_ID="", CERTIFICATE_AWS_SECRET_ACCESS_KEY="")
    def test_issue_without_certificate_credentials_fails_before_rendering(self):
        with patch.object(svc.requests, "post") as post:
            with self.assertRaises(svc.CertificateError) as caught:
                svc.issue_certificates(self.cohort)
        self.assertEqual(caught.exception.code, "certificate_aws_not_configured")
        post.assert_not_called()

    @override_settings(
        CERTIFICATE_AWS_ACCESS_KEY_ID="AKIATEST", CERTIFICATE_AWS_SECRET_ACCESS_KEY="s"
    )
    def test_aws_client_uses_the_certificate_credentials(self):
        with patch("boto3.client") as client:
            svc._aws_client("s3")
        self.assertEqual(client.call_args.kwargs["aws_access_key_id"], "AKIATEST")

    @RENDER
    def test_issue_without_confirm_is_a_dry_run(self):
        with patch.object(svc.requests, "post") as post:
            result = svc.issue_service({}, cohort_slug=self.cohort.slug)
        post.assert_not_called()
        self.assertFalse(result["executed"])
        self.assertEqual(result["graduate_count"], 1)

    @RENDER
    def test_named_issue_publishes_pdf_and_png_and_records_url(self):
        s3 = MagicMock()
        with patch.object(svc.requests, "post", return_value=_response()) as render:
            with patch.object(svc, "_s3_client", return_value=s3):
                result = svc.issue_service(
                    {"confirm": self.cohort.slug, "enrollment_ids": [self.graduate.pk]},
                    cohort_slug=self.cohort.slug,
                )
        self.assertTrue(result["executed"])
        keys = sorted(call.kwargs["Key"] for call in s3.put_object.call_args_list)
        cert_id = svc.certificate_hash("grad@example.com")
        self.assertEqual(
            keys, [f"ai-dev-tools/2026/{cert_id}.pdf", f"ai-dev-tools/2026/{cert_id}.png"]
        )
        self.assertEqual(s3.put_object.call_args.kwargs["Bucket"], "certificate.datatalks.club")
        self.graduate.refresh_from_db()
        self.assertEqual(
            self.graduate.certificate_url,
            f"https://certificate.datatalks.club/ai-dev-tools/2026/{cert_id}.pdf",
        )
        for call in render.call_args_list:
            spec = call.kwargs["json"]["data"]
            self.assertEqual(
                spec["qr"],
                svc.qr_data_uri(f"{site_url()}/certificates/ai-dev-tools/2026/{cert_id}"),
            )

    @RENDER
    def test_targeted_reissue_preserves_published_path_and_date(self):
        stored = "https://certificate.datatalks.club/earlier-course-slug/2026/original.pdf"
        Enrollment.objects.filter(pk=self.graduate.pk).update(certificate_url=stored)
        payload = {"enrollment_ids": [self.graduate.pk], "reissue_date": "2026-11-30"}
        s3 = MagicMock()
        with (
            patch.object(svc.requests, "post", return_value=_response()) as render,
            patch.object(svc, "_s3_client", return_value=s3),
        ):
            plan = svc.issue_service(payload, cohort_slug=self.cohort.slug)
            self.assertFalse(plan["executed"])
            self.assertEqual(plan["graduates"][0]["url"], stored)
            self.assertEqual(plan["date"], "30 November 2026")
            render.assert_not_called()
            self.assertFalse(
                AuditEvent.objects.filter(action="courses.certificate.reissued").exists()
            )
            result = svc.issue_service(
                {**payload, "confirm": self.cohort.slug}, cohort_slug=self.cohort.slug
            )
        self.assertTrue(result["executed"])
        self.assertEqual(
            [call.kwargs["Key"] for call in s3.put_object.call_args_list],
            ["earlier-course-slug/2026/original.pdf", "earlier-course-slug/2026/original.png"],
        )
        for call in render.call_args_list:
            spec = call.kwargs["json"]["data"]
            self.assertEqual(spec["certificate_url"], stored)
            self.assertEqual(
                spec["qr"],
                svc.qr_data_uri(f"{site_url()}/certificates/earlier-course-slug/2026/original"),
            )
            self.assertEqual(spec["dates"], "30 November 2026")
        self.graduate.refresh_from_db()
        self.assertEqual(self.graduate.certificate_url, stored)
        event = AuditEvent.objects.get(pk=result["issued"][0]["audit_event_id"])
        self.assertEqual(event.action, "courses.certificate.reissued")
        self.assertEqual(event.target_label, str(self.graduate.pk))

    def test_targeted_reissue_rejects_missing_ids_and_foreign_origin(self):
        payload = {"reissue_date": "2026-11-30", "confirm": self.cohort.slug}
        with patch.object(svc, "_s3_client") as s3:
            with self.assertRaises(svc.CertificateError) as caught:
                svc.issue_service(payload, cohort_slug=self.cohort.slug)
            self.assertEqual(caught.exception.code, "bad_enrollment_ids")
            Enrollment.objects.filter(pk=self.graduate.pk).update(
                certificate_url="https://elsewhere.test/ai-dev-tools/2026/original.pdf"
            )
            with self.assertRaises(svc.CertificateError) as caught:
                svc.issue_service(
                    {**payload, "enrollment_ids": [self.graduate.pk]},
                    cohort_slug=self.cohort.slug,
                )
            self.assertEqual(caught.exception.code, "invalid_existing_certificate")
            s3.assert_not_called()

    @RENDER
    def test_targeted_reissue_audits_and_invalidates_partial_publication(self):
        stored = "https://certificate.datatalks.club/earlier-course-slug/2026/original.pdf"
        Enrollment.objects.filter(pk=self.graduate.pk).update(certificate_url=stored)
        s3 = MagicMock()
        s3.put_object.side_effect = [{}, RuntimeError("upload failed")]
        payload = {
            "enrollment_ids": [self.graduate.pk],
            "reissue_date": "2026-11-30",
            "confirm": self.cohort.slug,
        }
        with (
            patch.object(svc.requests, "post", return_value=_response()),
            patch.object(svc, "_s3_client", return_value=s3),
            patch.object(svc, "invalidate_cdn") as invalidate,
            self.assertRaisesMessage(RuntimeError, "upload failed"),
        ):
            svc.issue_service(payload, cohort_slug=self.cohort.slug)
        self.assertEqual(
            invalidate.call_args.args[1],
            ["earlier-course-slug/2026/original.pdf", "earlier-course-slug/2026/original.png"],
        )
        attempt = AuditEvent.objects.get(action="courses.certificate.reissue_started")
        failure = AuditEvent.objects.get(action="courses.certificate.reissued")
        self.assertEqual(failure.metadata["attempt_id"], str(attempt.pk))
        self.assertEqual(failure.outcome, AuditEvent.Outcome.FAILED)
        self.assertEqual(failure.changes["published_objects"], 1)

    @RENDER
    def test_issue_sets_cache_control_and_skips_cdn_without_distribution(self):
        s3 = MagicMock()
        with patch.object(svc.requests, "post", return_value=_response()):
            with patch.object(svc, "_cloudfront_client") as cloudfront_factory:
                svc.issue_certificates(self.cohort, s3_client=s3)
        self.assertEqual(s3.put_object.call_count, 2)
        for call in s3.put_object.call_args_list:
            self.assertEqual(call.kwargs["CacheControl"], "public, max-age=300, must-revalidate")
        cloudfront_factory.assert_not_called()

    @RENDER
    def test_reissue_invalidates_the_published_paths_on_the_cdn(self):
        CertificateTemplate.objects.filter(course=self.cohort.course).update(
            cloudfront_distribution_id="E123EXAMPLE"
        )
        s3, cloudfront = MagicMock(), MagicMock()
        with patch.object(svc.requests, "post", return_value=_response()):
            svc.issue_certificates(self.cohort, s3_client=s3, cloudfront_client=cloudfront)
        cert_id = svc.certificate_hash("grad@example.com")
        kwargs = cloudfront.create_invalidation.call_args.kwargs
        self.assertEqual(kwargs["DistributionId"], "E123EXAMPLE")
        self.assertEqual(
            kwargs["InvalidationBatch"]["Paths"],
            {
                "Quantity": 2,
                "Items": [
                    f"/ai-dev-tools/2026/{cert_id}.pdf",
                    f"/ai-dev-tools/2026/{cert_id}.png",
                ],
            },
        )

    @RENDER
    def test_cdn_failure_does_not_undo_an_issue(self):
        CertificateTemplate.objects.filter(course=self.cohort.course).update(
            cloudfront_distribution_id="E123EXAMPLE"
        )
        cloudfront = MagicMock()
        cloudfront.create_invalidation.side_effect = RuntimeError("AccessDenied")
        with patch.object(svc.requests, "post", return_value=_response()):
            with self.assertLogs(svc.logger, level="ERROR"):
                issued = svc.issue_certificates(
                    self.cohort, s3_client=MagicMock(), cloudfront_client=cloudfront
                )
        self.assertEqual(len(issued), 1)
        self.graduate.refresh_from_db()
        self.assertTrue(self.graduate.certificate_url)

    @override_settings(CMP_STAFF_API_TOKEN="cmp", CMP_BASE_URL="https://cmp.invalid")
    def test_cmp_writeback_uses_legacy_payload(self):
        session = MagicMock()
        session.post.return_value = MagicMock(status_code=200)
        issued = [{"enrollment_id": self.graduate.pk, "name": "Ada", "url": "https://c/x.pdf"}]
        svc.write_urls_to_cmp(self.cohort, issued, session=session)
        args, kwargs = session.post.call_args
        self.assertEqual(args[0], "https://cmp.invalid/api/courses/ai-dev-tools-2026/certificates")
        self.assertEqual(
            kwargs["json"],
            {
                "certificates": [
                    {"email": "grad@example.com", "certificate_path": "https://c/x.pdf"}
                ]
            },
        )


class CertificateStudioTests(CertificateFixture):
    def setUp(self):
        staff = User.objects.create_user(
            username="cert-staff", email="s@example.com", password="pw", is_staff=True
        )
        staff.user_permissions.set(
            Permission.objects.filter(
                codename__in=["view_certificatetemplate", "change_certificatetemplate"]
            )
        )
        self.client.force_login(staff)

    def test_page_lists_cohort_with_date_and_preview_button(self):
        response = self.client.get("/studio/certificates")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "17 November 2026")
        self.assertContains(response, "Preview certificate")
        self.assertContains(response, "Rick Astley")

    @RENDER
    def test_preview_button_returns_a_pdf(self):
        with patch.object(svc.requests, "post", return_value=_response()):
            response = self.client.post(
                "/studio/certificates/ai-dev-tools-2026/preview", {"name": "Rick Astley"}
            )
        self.assertEqual(response["Content-Type"], "application/pdf")
        self.assertTrue(response.content.startswith(b"%PDF"))

    def test_generate_without_confirmation_issues_nothing(self):
        with patch.object(svc.requests, "post") as post:
            response = self.client.post("/studio/certificates/ai-dev-tools-2026/issue", {})
        self.assertEqual(response.status_code, 302)
        post.assert_not_called()

    def test_non_staff_is_denied(self):
        self.client.logout()
        self.assertNotEqual(self.client.get("/studio/certificates").status_code, 200)
