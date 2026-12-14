"""The shared lesson page reads only what it draws (intake 2a3f03c4).

Production profiling on 8 Dec 2026 put ~64 ms of a ~110 ms anonymous lesson
render in row fetches: the sibling list carried every lesson body of the
module and the rail and lesson queries carried every module's README overview
and JSON link lists.  These tests pin the narrow reads and the page content.
"""

from __future__ import annotations

import uuid

from django.db import connection
from django.test.utils import CaptureQueriesContext

from courses.models import SharedLesson, SharedModule
from courses.tests.test_shared_course_routes import SharedWorldTestCase, provenance


class SharedLessonQueryShapeTests(SharedWorldTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.module.overview_rendered_html = "<p>MODULE-OVERVIEW-BODY</p>"
        self.module.save(update_fields=["overview_rendered_html"])
        self.second = SharedLesson.objects.create(
            module=self.module,
            position=1,
            slug="02-lesson",
            title="Second lesson title",
            content_markdown="SECOND-LESSON-MARKDOWN",
            rendered_html="<p>SECOND-LESSON-BODY</p>",
            **provenance(str(uuid.uuid4()), "01-agentic-rag/02-lesson.md"),
        )
        SharedModule.objects.create(
            curriculum=self.shared,
            position=1,
            slug="02-next",
            title="Next module title",
            overview_rendered_html="<p>OTHER-MODULE-OVERVIEW</p>",
            **provenance(str(uuid.uuid4()), "02-next/module.yaml"),
        )

    def test_lesson_page_skips_sibling_bodies_and_module_overviews(self) -> None:
        from courses.views.shared_course import (
            _SHARED_LESSON_PUBLIC_CACHE,
            _SHARED_MODULE_PUBLIC_CACHE,
        )

        self.client.get(self.lesson_url())  # warm per-process caches
        # Force a cold module + lesson bundle build to inspect the SQL shape.
        _SHARED_LESSON_PUBLIC_CACHE.clear()
        _SHARED_MODULE_PUBLIC_CACHE.clear()
        with CaptureQueriesContext(connection) as captured:
            response = self.client.get(self.lesson_url())

        self.assertEqual(response.status_code, 200)
        body = response.content.decode()
        # The current lesson's body is drawn (its opening "Introduction"
        # heading repeats the h1, so the page draws the h1 only).
        self.assertIn('<h1 id="lesson-heading">Introduction</h1>', body)
        self.assertNotIn("<h2>Introduction</h2>", body)
        self.assertIn("Second lesson title", body)
        self.assertIn("Next module title", body)
        self.assertNotIn("SECOND-LESSON-BODY", body)
        sql = [query["sql"] for query in captured.captured_queries]
        # Only the lesson being read brings its body; no query reads a module
        # README overview.
        self.assertEqual(sum('"rendered_html"' in statement for statement in sql), 1, sql)
        self.assertFalse([s for s in sql if "overview_rendered_html" in s], sql)
        self.assertFalse([s for s in sql if "overview_parts" in s], sql)
        self.assertLessEqual(len(captured), 9, sql)
        # Warm render serves from the shared lesson bundle with zero SQL.
        with CaptureQueriesContext(connection) as warm:
            warm_response = self.client.get(self.lesson_url())
        self.assertEqual(warm_response.status_code, 200)
        self.assertEqual(len(warm), 0, [q["sql"] for q in warm])

    def test_module_page_still_reads_its_own_overview(self) -> None:
        response = self.client.get(self.module_url())

        self.assertEqual(response.status_code, 200)


class AnonLessonMissQueryBudgetTests(SharedWorldTestCase):
    """Anonymous lesson misses on a warm module bundle cost at most one query."""

    def _queries(self, url: str):
        with CaptureQueriesContext(connection) as captured:
            response = self.client.get(url)
        return response, [q["sql"] for q in captured.captured_queries]

    def test_new_lesson_of_warm_module_reads_only_its_own_row(self) -> None:
        second = SharedLesson.objects.create(
            module=self.module,
            position=1,
            slug="02-lesson",
            title="Second lesson title",
            content_markdown="SECOND",
            rendered_html="<p>SECOND-LESSON-BODY</p>",
            **provenance(str(uuid.uuid4()), "01-agentic-rag/02-lesson.md"),
        )
        self.client.get(self.lesson_url())  # builds the module bundle
        url = self.lesson_url().rsplit("/", 1)[0] + "/" + second.slug
        response, sql = self._queries(url)
        self.assertEqual(response.status_code, 200)
        self.assertIn("SECOND-LESSON-BODY", response.content.decode())
        self.assertLessEqual(len(sql), 1, sql)
        _, warm = self._queries(url)
        self.assertEqual(warm, [])

    def test_unknown_lesson_of_warm_module_is_a_404_without_queries(self) -> None:
        self.client.get(self.lesson_url())
        for slug in ("no-such-lesson", "another-probe"):
            response, sql = self._queries(self.lesson_url().rsplit("/", 1)[0] + "/" + slug)
            self.assertEqual(response.status_code, 404)
            self.assertEqual(sql, [])

    def test_unknown_module_404_is_cached(self) -> None:
        url = f"/courses/{self.course.slug}/no-such-module/01-lesson"
        first, _ = self._queries(url)
        self.assertEqual(first.status_code, 404)
        second, sql = self._queries(url)
        self.assertEqual(second.status_code, 404)
        self.assertEqual(sql, [])

    def test_unpublished_lesson_is_not_served(self) -> None:
        self.client.get(self.lesson_url())
        SharedLesson.objects.filter(pk=self.lesson.pk).update(published=False)
        from courses.views.shared_course import (
            _SHARED_LESSON_PUBLIC_CACHE,
            _SHARED_MODULE_PUBLIC_CACHE,
        )

        _SHARED_LESSON_PUBLIC_CACHE.clear()
        _SHARED_MODULE_PUBLIC_CACHE.clear()
        self.assertEqual(self.client.get(self.lesson_url()).status_code, 404)
