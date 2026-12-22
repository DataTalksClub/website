"""Regression coverage for the ASL neighbour links and projects directory."""

from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory

from community_base.content_sync.checkout import ImmutableCheckout
from community_base.content_sync.models import ContentSource
from community_base.content_sync.parsers import get_parser
from django.test import TestCase

from content.catalogue import OTHER_PROJECTS_KIND
from content.sync_parsers.base import ContentParserError
from test_support.course_catalog import build_reviewed_catalog

BUILDCAMP = "https://aishippinglabs.com/courses/ai-buildcamp"
AI_HERO = "https://aishippinglabs.com/courses/aihero"


def link(href: str, anchor: str, css_class: str) -> str:
    return f'<a class="{css_class}" href="{href}">{anchor}</a>'


class AslInterlinkTests(TestCase):
    @classmethod
    def setUpTestData(cls) -> None:
        build_reviewed_catalog()

    def test_footer_links_to_the_directory_once(self) -> None:
        for path in ("/", "/courses/", "/courses/llm-zoomcamp"):
            with self.subTest(path=path):
                response = self.client.get(path, follow=True)
                self.assertContains(
                    response,
                    link("/projects", "Our other projects", "site-footer-nav-link app-link"),
                    count=1,
                    html=True,
                )
                footer = response.content.decode().split('<footer class="site-footer">')[1]
                footer = footer.split("</footer>")[0]
                self.assertNotIn("Free and paid AI courses", footer)
                self.assertNotIn(BUILDCAMP, footer)
                self.assertNotIn(AI_HERO, footer)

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


class OtherProjectsTests(TestCase):
    def test_directory_renders_the_synced_project(self) -> None:
        self.assertEqual(self.client.get("/projects").status_code, 404)
        slash_missing = self.client.get("/projects/")
        self.assertEqual(slash_missing.status_code, 301)
        self.assertEqual(slash_missing["Location"], "/projects")
        source, _ = ContentSource.objects.get_or_create(
            slug="dtc-content", defaults={"repo_name": "DataTalksClub/content"}
        )
        parser = get_parser(OTHER_PROJECTS_KIND)
        with TemporaryDirectory() as directory:
            editorial_file = Path(directory) / "other-projects.yaml"
            editorial_file.write_text(
                "- title: Example project\n"
                "  description: An example description.\n"
                "  url: https://example.com/project\n",
                encoding="utf-8",
            )
            with ImmutableCheckout(Path(directory), commit_sha="a" * 40) as checkout:
                [item] = parser.discover(checkout, source)
                parser.upsert(item, source, None)

        response = self.client.get("/projects")
        self.assertContains(response, "<h1 class='page-title'>Our other projects</h1>", html=True)
        self.assertContains(
            response, '<a href="https://example.com/project">Example project</a>', html=True
        )
        self.assertContains(response, "An example description.")
        self.assertContains(response, 'rel="canonical" href="https://datatalks.club/projects"')
        self.assertEqual(self.client.post("/projects").status_code, 405)
        self.assertEqual(self.client.post("/projects/").status_code, 405)

    def test_sync_rejects_an_unsafe_project_link(self) -> None:
        source, _ = ContentSource.objects.get_or_create(
            slug="dtc-content", defaults={"repo_name": "DataTalksClub/content"}
        )
        parser = get_parser(OTHER_PROJECTS_KIND)
        with TemporaryDirectory() as directory:
            (Path(directory) / "other-projects.yaml").write_text(
                "- {title: Example, description: Unsafe link, url: 'javascript:alert(1)'}",
                encoding="utf-8",
            )
            with (
                ImmutableCheckout(Path(directory), commit_sha="a" * 40) as checkout,
                self.assertRaisesMessage(ContentParserError, "invalid HTTPS URL"),
            ):
                parser.discover(checkout, source)
