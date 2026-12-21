from __future__ import annotations

import json
import re

from django.test import TestCase
from django.urls import reverse


class ParquetViewerViewTests(TestCase):
    def test_page_renders_static_copy_explainers_faq_and_cta_without_js(self) -> None:
        response = self.client.get(reverse("parquet-viewer"))
        self.assertEqual(response.status_code, 200)
        html = response.content.decode("utf-8")

        # Title, H1 and answer block
        self.assertIn(
            "<title>Parquet File Viewer: open a .parquet file in your browser"
            " — DataTalks.Club</title>",
            html,
        )
        self.assertIn(
            'href="/courses/de-zoomcamp?utm_source=datatalks'
            '&amp;utm_medium=tool&amp;utm_campaign=parquet-viewer"',
            html,
        )
        self.assertIn("Parquet File Viewer: open a .parquet file in your browser", html)
        self.assertIn("never uploaded", html)
        self.assertIn('href="https://datatalks.club/tools/parquet-viewer/"', html)

        # Static explainer headings and teaching content (readable with JS disabled)
        self.assertIn("What you see in a Parquet file", html)
        self.assertIn("How to read the schema", html)
        self.assertIn("Physical types versus logical types", html)
        self.assertIn("Required, optional, and repeated fields", html)
        self.assertIn("Why nested columns look like a tree", html)

        # Canonical FAQ section with all four brief questions and FAQPage JSON-LD
        for question in (
            "Is my file uploaded anywhere?",
            "How large a file can I open?",
            "Why are some column statistics missing?",
            "How do I read a Parquet file in Python?",
        ):
            self.assertIn(question, html)
        self.assertIn("256 MiB", html)
        self.assertIn("not stored in this file", html)
        self.assertIn("pd.read_parquet", html)
        self.assertIn('"@type": "FAQPage"', html)

        # Primary CTA with exact UTM campaign parameters + plain newsletter link
        self.assertIn(
            'href="/courses/de-zoomcamp?utm_source=datatalks&amp;utm_medium=tool&amp;utm_campaign=parquet-viewer"',
            html,
        )
        self.assertIn('href="/newsletter"', html)

        # Outbound links so the page is not a dead end, and no Academy pitch
        self.assertIn('href="/courses/de-zoomcamp"', html)
        self.assertIn('href="/wiki/data-lake"', html)
        self.assertNotIn("data-academy-cta", html)

        # Only one primary CTA button on the entire page
        self.assertEqual(html.count("cta-primary"), 1)

    def test_slashless_path_permanently_redirects_to_canonical_trailing_slash(self) -> None:
        response = self.client.get("/tools/parquet-viewer")
        self.assertEqual(response.status_code, 301)
        self.assertEqual(response["Location"], "/tools/parquet-viewer/")

    def test_post_is_rejected_so_no_file_upload_endpoint_exists(self) -> None:
        response = self.client.post(
            "/tools/parquet-viewer/",
            data={"file": b"PAR1"},
        )
        self.assertEqual(response.status_code, 405)

    def test_faq_structured_data_is_valid_json_ld(self) -> None:
        response = self.client.get(reverse("parquet-viewer"))
        html = response.content.decode("utf-8")
        blocks = [
            json.loads(raw)
            for raw in re.findall(
                r'<script type="application/ld\+json">(.*?)</script>',
                html,
                re.DOTALL,
            )
        ]
        faq_blocks = [block for block in blocks if block.get("@type") == "FAQPage"]
        self.assertEqual(len(faq_blocks), 1)
        self.assertEqual(len(faq_blocks[0]["mainEntity"]), 4)

    def test_main_sitemap_includes_parquet_viewer(self) -> None:
        response = self.client.get("/sitemaps/main.xml")
        self.assertEqual(response.status_code, 200)
        self.assertContains(
            response,
            "<loc>https://datatalks.club/tools/parquet-viewer/</loc>",
        )
