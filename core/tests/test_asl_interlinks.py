"""The DataTalks.Club pages that link to the AI Shipping Labs course pages.

Every link goes to the course page itself -- never GitHub, never a checkout --
with the anchor text the placement was approved with (owner, 2026-12-21).
"""

from __future__ import annotations

from django.test import TestCase

from test_support.course_catalog import build_reviewed_catalog

BUILDCAMP = "https://aishippinglabs.com/courses/ai-buildcamp"
AI_HERO = "https://aishippinglabs.com/courses/aihero"


def link(href: str, anchor: str, css_class: str) -> str:
    return f'<a class="{css_class}" href="{href}">{anchor}</a>'


class AslInterlinkTests(TestCase):
    @classmethod
    def setUpTestData(cls) -> None:
        build_reviewed_catalog()

    def test_the_footer_block_links_both_course_pages_sitewide(self) -> None:
        for path in ("/", "/courses/", "/courses/llm-zoomcamp"):
            with self.subTest(path=path):
                response = self.client.get(path, follow=True)
                self.assertContains(response, "Free and paid AI courses")
                self.assertContains(
                    response,
                    link(BUILDCAMP, "AI Engineering Buildcamp", "site-footer-nav-link app-link"),
                    html=True,
                )
                self.assertContains(
                    response,
                    link(AI_HERO, "AI Hero", "site-footer-nav-link app-link"),
                    html=True,
                )

    def test_the_homepage_links_the_buildcamp(self) -> None:
        response = self.client.get("/")
        self.assertContains(
            response,
            link(BUILDCAMP, "AI Engineering Buildcamp: from RAG to agents", "band-link"),
            html=True,
        )

    def test_llm_zoomcamp_links_the_buildcamp_and_ai_hero(self) -> None:
        response = self.client.get("/courses/llm-zoomcamp")
        self.assertContains(
            response,
            link(BUILDCAMP, "the paid cohort version: AI Engineering Buildcamp", "band-link"),
            html=True,
        )
        self.assertContains(
            response,
            link(AI_HERO, "AI Hero: a free 7-day agents course", "band-link"),
            html=True,
        )

    def test_other_course_families_carry_no_neighbour_sentence(self) -> None:
        response = self.client.get("/courses/ai-dev-tools-zoomcamp")
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "data-asl-neighbour")
