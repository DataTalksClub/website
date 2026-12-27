"""The public course certificate page and its share panel (community-base certificate_share)."""

from unittest import mock
from urllib.parse import parse_qs, urlsplit

from django.contrib.auth import get_user_model
from django.test import TestCase

from courses import certificate_pages
from courses.tests.course_view_base import CourseDetailViewTestBase

PDF = "https://certificate.datatalks.club/{slug}/{year}/0123abcd.pdf"


class CertificateAddressTests(TestCase):
    def test_parses_the_pipeline_file_url(self):
        address = certificate_pages.certificate_address(
            "https://certificate.datatalks.club/mlops-zoomcamp/2025/9f8e7d.pdf"
        )
        self.assertEqual(
            address, certificate_pages.CertificateAddress("mlops-zoomcamp", 2025, "9f8e7d")
        )
        self.assertEqual(
            certificate_pages.certificate_page_path(
                "https://certificate.datatalks.club/mlops-zoomcamp/2025/9f8e7d.pdf"
            ),
            "/certificates/mlops-zoomcamp/2025/9f8e7d",
        )
        self.assertEqual(
            certificate_pages.certificate_image_url("https://c.example/a/2025/x.pdf"),
            "https://c.example/a/2025/x.png",
        )

    def test_other_shapes_have_no_page(self):
        for url in (
            "",
            "https://example.com/certificate.pdf",
            "https://x/a/b/c.png",
            "https://x/a/notyear/c.pdf",
        ):
            self.assertIsNone(certificate_pages.certificate_address(url), url)
            self.assertEqual(certificate_pages.certificate_page_path(url), "")


class CertificatePageTests(CourseDetailViewTestBase):
    def setUp(self):
        super().setUp()
        self.pdf = PDF.format(slug="test-course", year=2025)
        self.enrollment.certificate_url = self.pdf
        self.enrollment.certificate_name = "Ada Lovelace"
        self.enrollment.save()
        self.page = certificate_pages.certificate_page_path(self.pdf)
        head = mock.patch.object(certificate_pages.requests, "head")
        self.head = head.start()
        self.head.return_value.status_code = 200
        self.addCleanup(head.stop)

    def test_visitor_sees_certificate_and_course_cta_without_share_panel(self):
        response = self.client.get(self.page)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Ada Lovelace completed")
        self.assertContains(response, self.pdf.removesuffix(".pdf") + ".png")
        self.assertContains(response, "Take the course")
        self.assertNotContains(response, "Share your certificate")

    def test_recipient_sees_share_panel(self):
        self.client.force_login(self.enrollment.student)
        response = self.client.get(self.page)
        self.assertContains(response, "Share your certificate")
        share = response.context["share"]
        self.assertTrue(share.page_url.endswith(self.page))
        query = parse_qs(urlsplit(share.linkedin_add_url).query)
        self.assertEqual(query["organizationName"], ["DataTalks.Club"])
        self.assertEqual(query["certUrl"], [share.page_url])
        self.assertIn(share.image_url, share.readme_markdown)
        self.assertContains(response, "GitHub profile README")
        self.assertContains(response, "Your own site or blog")
        self.assertContains(response, "Personal page or portfolio")

    def test_codename_only_recipient_is_shown_as_the_learner(self):
        self.enrollment.certificate_name = None
        self.enrollment.display_name = "Competent Herschel"
        self.enrollment.save(update_fields=["certificate_name", "display_name"])
        response = self.client.get(self.page)
        self.assertContains(response, "the learner completed")
        self.assertNotContains(response, "Competent Herschel")

    def test_another_member_sees_no_share_panel(self):
        other = get_user_model().objects.create_user(
            username="other-cert", email="other-cert@example.com", password="x"
        )
        self.client.force_login(other)
        self.assertNotContains(self.client.get(self.page), "Share your certificate")

    def test_certificate_without_png_falls_back_to_text(self):
        self.head.return_value.status_code = 403
        self.client.force_login(self.enrollment.student)
        response = self.client.get(self.page)
        self.assertContains(response, "Certificate of completion")
        self.assertNotContains(response, "0123abcd.png")
        self.assertEqual(response.context["share"].image_url, "")

    def test_unknown_certificate_is_404(self):
        self.assertEqual(self.client.get("/certificates/nope/2025/abc").status_code, 404)
        slash = self.client.get("/certificates/nope/2025/abc/")
        self.assertEqual(slash.status_code, 301)
        self.assertEqual(slash["Location"], "/certificates/nope/2025/abc")

    def test_course_page_links_to_certificate_page(self):
        response = self.get_course_response(login=True)
        self.assertContains(response, f'href="{self.page}"')
