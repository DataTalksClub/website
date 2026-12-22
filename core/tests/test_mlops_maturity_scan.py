from __future__ import annotations

import json
import re

from django.test import TestCase

from core.cache_policy import EDITORIAL_DETAIL, ROUTE_CACHE_CLASSES
from core.mlops_scan import (
    MLOPS_COURSE_PATH,
    MLOPS_CTA_URL,
    SCAN_AREAS,
    SCAN_CANONICAL_URL,
    SCAN_FAQ,
    SCAN_LEVELS,
    SCAN_PUBLIC_PATH,
)
from core.source_policy import umami_public_path
from courses.models import Cohort, Course


class MLOpsMaturityScanTests(TestCase):
    def test_scan_data_covers_six_areas_eighteen_questions_and_contiguous_levels(self) -> None:
        self.assertEqual(len(SCAN_AREAS), 6)
        question_ids: list[str] = []
        for index, area in enumerate(SCAN_AREAS, start=1):
            self.assertEqual(area["number"], index)
            self.assertEqual(len(area["questions"]), 3)
            self.assertTrue(area["module_url"].startswith("/courses/mlops-zoomcamp/0"))
            for q in area["questions"]:
                question_ids.append(q["id"])
                scores = [score for score, _label in q["options"]]
                self.assertEqual(scores, [0, 1, 2])
        self.assertEqual(len(question_ids), 18)
        self.assertEqual(len(set(question_ids)), 18)

        self.assertEqual([lvl["level"] for lvl in SCAN_LEVELS], [0, 1, 2, 3])
        self.assertEqual(SCAN_LEVELS[0]["min_score"], 0)
        self.assertEqual(SCAN_LEVELS[-1]["max_score"], 36)
        for prev, curr in zip(SCAN_LEVELS, SCAN_LEVELS[1:], strict=False):
            self.assertEqual(prev["max_score"] + 1, curr["min_score"])

        self.assertEqual(len(SCAN_FAQ), 4)

    def test_page_renders_server_side_html_and_client_payload(self) -> None:
        response = self.client.get(SCAN_PUBLIC_PATH)
        self.assertEqual(response.status_code, 200)
        html = response.content.decode("utf-8")

        self.assertIn(f'<link rel="canonical" href="{SCAN_CANONICAL_URL}">', html)
        self.assertIn("<h1>MLOps maturity scan</h1>", html)
        self.assertIn("<noscript>", html)
        self.assertIn("The four MLOps maturity levels", html)
        self.assertIn("Frequently asked questions", html)
        self.assertIn("Copy my result", html)
        self.assertIn(f'href="{MLOPS_COURSE_PATH}"', html)

        # Both result CTA and bottom CTA use the exact confirmed registration URL with UTM.
        self.assertEqual(html.count(MLOPS_CTA_URL.replace("&", "&amp;")), 2)
        self.assertNotIn("DataTalks.Club Academy", html)
        self.assertNotIn("/academy/", html.split("<main", 1)[1].split("</main>", 1)[0])

        # Every question and all 4 levels are server-rendered HTML (readable with JS off).
        for area in SCAN_AREAS:
            self.assertIn(area["title"], html)
            for q in area["questions"]:
                self.assertIn(q["prompt"], html)
        for lvl in SCAN_LEVELS:
            self.assertIn(f"Level {lvl['level']} — {lvl['name']}", html)
        self.assertTemplateUsed(response, "core/_faq.html")
        self.assertContains(response, '<details class="faq-list-item"', count=len(SCAN_FAQ))
        for faq in SCAN_FAQ:
            self.assertIn(faq["question"], html)

        # Embedded JSON config is valid and carries 18 questions / maxScore 36.
        match = re.search(
            r'<script id="mlops-scan-data" type="application/json">(.*?)</script>',
            html,
            re.DOTALL,
        )
        self.assertIsNotNone(match)
        payload = json.loads(match.group(1))  # type: ignore[union-attr]
        self.assertEqual(payload["totalQuestions"], 18)
        self.assertEqual(payload["maxScore"], 36)
        self.assertEqual(len(payload["areas"]), 6)

    def test_scan_is_read_only_and_redirects_without_trailing_slash(self) -> None:
        post_response = self.client.post(SCAN_PUBLIC_PATH, {"q1_1": "2"})
        self.assertEqual(post_response.status_code, 405)

        redirect_response = self.client.get("/tools/mlops-maturity-scan")
        self.assertEqual(redirect_response.status_code, 301)
        self.assertEqual(redirect_response["Location"], SCAN_PUBLIC_PATH)

    def test_route_is_classified_for_cache_umami_and_sitemap(self) -> None:
        self.assertEqual(
            ROUTE_CACHE_CLASSES["core.mlops_scan.mlops_maturity_scan"],
            EDITORIAL_DETAIL,
        )
        self.assertTrue(umami_public_path(SCAN_PUBLIC_PATH))

        sitemap = self.client.get("/sitemaps/main.xml")
        self.assertEqual(sitemap.status_code, 200)
        self.assertIn(f"<loc>{SCAN_CANONICAL_URL}</loc>", sitemap.content.decode("utf-8"))

    def test_mlops_zoomcamp_course_pages_link_to_maturity_scan(self) -> None:
        course = Course.objects.create(
            slug="mlops-zoomcamp",
            title="MLOps Zoomcamp",
            description="Production ML course",
            visible=True,
        )
        Cohort.objects.create(
            course=course,
            slug="mlops-zoomcamp-2025",
            identifier="2025",
            title="MLOps Zoomcamp 2025",
            visible=True,
        )
        other = Course.objects.create(
            slug="de-zoomcamp",
            title="Data Engineering Zoomcamp",
            description="DE course",
            visible=True,
        )
        Cohort.objects.create(
            course=other,
            slug="de-zoomcamp-2025",
            identifier="2025",
            title="Data Engineering Zoomcamp 2025",
            visible=True,
        )

        family_resp = self.client.get("/courses/mlops-zoomcamp")
        self.assertEqual(family_resp.status_code, 200)
        family_html = family_resp.content.decode("utf-8")
        self.assertIn('href="/tools/mlops-maturity-scan/">MLOps maturity scan</a>', family_html)

        cohort_resp = self.client.get("/courses/mlops-zoomcamp/2025")
        self.assertEqual(cohort_resp.status_code, 200)
        cohort_html = cohort_resp.content.decode("utf-8")
        self.assertIn('href="/tools/mlops-maturity-scan/">MLOps maturity scan</a>', cohort_html)

        other_resp = self.client.get("/courses/de-zoomcamp")
        self.assertEqual(other_resp.status_code, 200)
        self.assertNotIn("/tools/mlops-maturity-scan/", other_resp.content.decode("utf-8"))
