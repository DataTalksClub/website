"""The course landing pages promise the certificate the platform issues.

``courses/_certificate_preview.html`` draws the certificate as a simplified
picture of the artifact the generator renders (banner-generator's
dtc-zoomcamp-certificate), and both landing pages include it so a reader
knows finishing the course ends in a certificate.  The card keeps its own
theme-invariant palette (the artifact is a white sheet with blue lettering
in either theme), so — like every page-local palette in this system — its
colours must live in the token block and never inline in a rule.
"""

import re
from pathlib import Path

from django.test import SimpleTestCase

TEMPLATES_DIR = Path(__file__).resolve().parents[1] / "templates/courses"
COHORT_LANDING = TEMPLATES_DIR / "course.html"
FAMILY_LANDING = TEMPLATES_DIR / "course_family.html"
# The family landing's public chapters (intake 912defc0).
FAMILY_PUBLIC_BODY = TEMPLATES_DIR / "_family_public_body.html"
# The certificate-preview rules ship in the course landing page's feature sheet
# (intake 1c968197), not an inline <style> partial.
STYLES = Path(__file__).resolve().parents[2] / "core/static/core/css/course-family.css"
PREVIEW = TEMPLATES_DIR / "_certificate_preview.html"
STATIC_DIR = Path(__file__).resolve().parents[1] / "static/courses"
CERT_ASSETS = (
    "alexey-signature.svg",
    "certificate-background.svg",
    "certificate-dtc-logo.svg",
    "certificate-main-deco.svg",
    "certificate-name-deco-left.svg",
    "certificate-name-deco-right.svg",
    "certificate-qr-overlay.svg",
    "certificate-qr-rick.svg",
)

COLOR_LITERAL = re.compile(r"#[0-9a-fA-F]{3,8}\b|\b(?:rgba?|hsla?)\(")


class CertificateSectionContractTests(SimpleTestCase):
    def test_only_the_course_landing_shows_the_sample_certificate(self) -> None:
        """The sample motivates joining; a cohort's learners have not earned it.

        Owner, 2026-12-06: the cohort page shows no certificate preview, only
        the learner's own issued certificate link.
        """

        source = FAMILY_LANDING.read_text()
        self.assertIn('{% design_system_css "course-registration" "course-family" %}', source)
        self.assertIn(
            '{% include "courses/_certificate_preview.html" %}', FAMILY_PUBLIC_BODY.read_text()
        )
        cohort = COHORT_LANDING.read_text()
        self.assertNotIn('"course-family"', cohort)
        self.assertNotIn("_certificate_preview.html", cohort)
        self.assertNotIn("certificate-heading", cohort)

    def test_certificate_names_the_course_from_the_database(self) -> None:
        """The course line is data, never a hardcoded course name."""

        source = PREVIEW.read_text()
        self.assertIn("certificate_course_name|default:course_family.title", source)

    def test_the_artifact_assets_are_shipped(self) -> None:
        for asset in CERT_ASSETS:
            with self.subTest(asset=asset):
                self.assertTrue((STATIC_DIR / asset).is_file())
        source = PREVIEW.read_text()
        self.assertIn("courses/alexey-signature.svg", source)
        self.assertIn("courses/certificate-qr-rick.svg", source)
        self.assertIn("courses/certificate-qr-overlay.svg", source)
        self.assertIn("Rick Astley", source)
        self.assertNotIn("Your Name", source)

    def test_certificate_qr_overlay_xlink_hrefs_resolve(self) -> None:
        """Every xlink:href in the QR overlay must point at an id in the file."""

        import xml.etree.ElementTree as ET

        path = STATIC_DIR / "certificate-qr-overlay.svg"
        root = ET.parse(path).getroot()
        ids = {element.get("id") for element in root.iter() if element.get("id")}
        xlink = "{http://www.w3.org/1999/xlink}href"
        for element in root.iter():
            href = element.get(xlink)
            if href is None:
                continue
            with self.subTest(href=href):
                self.assertTrue(href.startswith("#"), f"non-local href: {href!r}")
                self.assertIn(href[1:], ids, f"unresolved href: {href!r}")

    def test_certificate_colours_live_in_the_token_block(self) -> None:
        source = STYLES.read_text()
        start = source.index(":root {")
        end = source.index("}", start)
        rules_after_token_block = source[:start] + source[end:]
        outside = COLOR_LITERAL.search(rules_after_token_block)
        self.assertIsNone(
            outside,
            f"colour literal outside the token block: {outside!r}",
        )
