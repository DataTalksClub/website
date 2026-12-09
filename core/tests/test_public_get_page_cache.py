"""Public GETs that rendered cold for every anonymous visitor are now stored (intake 9da950e8).

The Academy pages, the FAQ JSON exports and the sitemap sections reached the
origin past the edge and rendered every time; the one-segment legacy course
redirect carried no ``Cache-Control`` at all.
"""

from __future__ import annotations

from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext

from academy.tests import content as academy_fixture
from core.page_cache import reset_page_cache_state
from courses.models import Course
from test_support.course_catalog import make_cohort


@override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True)
class PublicGetPageCacheTests(TestCase):
    def setUp(self) -> None:
        super().setUp()
        reset_page_cache_state()
        self.addCleanup(reset_page_cache_state)

    def _assert_second_request_is_a_hit(self, path: str, content_type: str) -> None:
        first = self.client.get(path)
        self.assertEqual(first.status_code, 200, path)
        self.assertTrue(first["Content-Type"].startswith(content_type), first["Content-Type"])
        with CaptureQueriesContext(connection) as captured:
            second = self.client.get(path)
        self.assertEqual(second.headers.get("X-Page-Cache"), "HIT", path)
        self.assertEqual(second.content, first.content, path)
        self.assertTrue(second["Content-Type"].startswith(content_type))
        self.assertLessEqual(len(captured), 2, path)

    def test_faq_json_exports_are_stored(self) -> None:
        self._assert_second_request_is_a_hit("/faq/json/courses.json", "application/json")

    def test_sitemap_sections_are_stored(self) -> None:
        for section in ("blog", "podcast"):
            with self.subTest(section=section):
                self._assert_second_request_is_a_hit(
                    f"/sitemaps/{section}.xml", "application/xml"
                )

    def test_academy_pages_are_stored(self) -> None:
        academy_fixture.publish()
        self._assert_second_request_is_a_hit("/academy/", "text/html")

    def test_legacy_course_redirect_is_cacheable(self) -> None:
        family = Course.objects.create(slug="alias-family", title="Alias Zoomcamp", visible=True)
        cohort = make_cohort(family, 2025)
        response = self.client.get(f"/{cohort.slug}/")
        self.assertEqual(response.status_code, 301)
        self.assertIn("public", response.get("Cache-Control", ""))
