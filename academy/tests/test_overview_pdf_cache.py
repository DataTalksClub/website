"""Repeat anonymous overview-PDF hits run no SQL and no re-render.

Production (Dec 2026): ``GET /academy/<name>/overview(-de)?.pdf`` paid a
catalogue read and a reportlab render on every worker that had not drawn the
file yet (p50 159 ms, p95 2658 ms, ~173 ms CPU).  The file is pure in its
program row, so it is built once per sync per (program, file) and kept in this
worker and the shared cache; a repeat hit serves the stored bytes (or a 304
for a matching ``If-None-Match``) with zero SQL statements.
"""

from __future__ import annotations

from unittest import mock

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext

from academy import views
from academy.tests import content as fixture
from academy.tests.test_academy import _clear_academy
from test_support.cache_clearing import clear_all_read_caches

PATH = "/academy/ai-engineering/overview.pdf"
GERMAN = "/academy/ai-engineering/overview-de.pdf"


def _non_cache_statements(captured: CaptureQueriesContext) -> list[str]:
    return [
        query["sql"]
        for query in captured.captured_queries
        if "django_anonymous_page_cache" not in query["sql"] and "django_cache" not in query["sql"]
    ]


def _reset() -> None:
    clear_all_read_caches()
    views._clear_overview_cache()


class OverviewPdfSharedCacheTests(TestCase):
    def setUp(self) -> None:
        super().setUp()
        _clear_academy()
        fixture.publish()
        _reset()

    def tearDown(self) -> None:
        _reset()
        super().tearDown()

    def test_a_repeat_anonymous_hit_runs_no_sql_and_reuses_the_bytes(self) -> None:
        first = self.client.get(PATH)
        self.assertEqual(first.status_code, 200)
        self.assertTrue(first.content.startswith(b"%PDF"))
        self.assertEqual(first["Cache-Control"], "public, max-age=300")
        self.assertEqual(first["Link"], f'<https://datatalks.club{PATH}>; rel="canonical"')
        self.assertEqual(first["X-Content-Type-Options"], "nosniff")
        with CaptureQueriesContext(connection) as captured:
            second = self.client.get(PATH)
        self.assertEqual(_non_cache_statements(captured), [])
        self.assertEqual(second.content, first.content)
        self.assertEqual(second["ETag"], first["ETag"])

    def test_a_matching_if_none_match_returns_304_with_no_sql(self) -> None:
        first = self.client.get(PATH)
        etag = first["ETag"]
        self.assertTrue(etag)
        with CaptureQueriesContext(connection) as captured:
            again = self.client.get(PATH, HTTP_IF_NONE_MATCH=etag)
        self.assertEqual(again.status_code, 304)
        self.assertEqual(again.content, b"")
        self.assertEqual(again["ETag"], etag)
        self.assertEqual(_non_cache_statements(captured), [])

    def test_a_cold_worker_reuses_the_shared_entry_without_a_render(self) -> None:
        first = self.client.get(PATH)
        # A new worker: process-local entries are gone, the shared tier is warm.
        views._overview_cache.clear()
        with mock.patch(
            "academy.views.documents.overview", side_effect=AssertionError("must not render")
        ):
            with CaptureQueriesContext(connection) as captured:
                second = self.client.get(PATH)
        self.assertEqual(_non_cache_statements(captured), [])
        self.assertEqual(second.content, first.content)
        self.assertEqual(second["ETag"], first["ETag"])

    def test_a_program_change_rebuilds_the_file(self) -> None:
        before = self.client.get(PATH)
        self.assertEqual(before.status_code, 200)
        files = fixture.syllabus_files_copy()
        files["ai-engineering"]["overview"]["en"] = (
            "# AI Engineering\n\nLast updated on 28 November 2026.\n\n"
            "The rebuilt program runs {{ weeks }} weeks."
        )
        _clear_academy()
        fixture.publish(fixture.academy_tree(syllabus_files=files))
        after = self.client.get(PATH)
        self.assertEqual(after.status_code, 200)
        self.assertNotEqual(after.content, before.content)
        self.assertNotEqual(after["ETag"], before["ETag"])

    def test_both_languages_share_nothing_but_the_program(self) -> None:
        english = self.client.get(PATH)
        german = self.client.get(GERMAN)
        self.assertEqual(english.status_code, 200)
        self.assertEqual(german.status_code, 200)
        self.assertNotEqual(english.content, german.content)
        with CaptureQueriesContext(connection) as captured:
            again_en = self.client.get(PATH)
            again_de = self.client.get(GERMAN)
        self.assertEqual(_non_cache_statements(captured), [])
        self.assertEqual(again_en.content, english.content)
        self.assertEqual(again_de.content, german.content)
