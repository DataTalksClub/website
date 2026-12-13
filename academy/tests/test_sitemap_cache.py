"""The Academy sitemap is a page-cache entry with a stamp-keyed body.

Production (Dec 2026): every anonymous ``/sitemaps/academy.xml`` bypassed the
page cache and scanned ``SyncedDocument`` for lastmods on each request (~135 ms
of view time).  The view is now reviewed into ``CACHEABLE_VIEWS`` (content
family, count-free), and its XML is built once per content sync per process.
"""

from __future__ import annotations

import re
from unittest.mock import patch

from django.apps import apps
from django.core.cache import caches
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext

from academy import views
from academy.tests import content as fixture
from academy.tests.test_academy import _clear_academy
from content.models import SyncedDocument
from core.page_cache import (
    ANONYMOUS_BYPASS_ALLOWED,
    CACHEABLE_VIEWS,
    CONTENT_FAMILY,
    COUNT_FREE_VIEWS,
    _handle_model_write,
    _write_family,
    _write_kind,
    reset_page_cache_state,
    view_families,
)
from test_support.cache_clearing import clear_all_read_caches

SITEMAP = "/sitemaps/academy.xml"
VIEW = "academy.views.sitemap"


def _non_cache_statements(captured: CaptureQueriesContext) -> list[str]:
    return [
        query["sql"]
        for query in captured.captured_queries
        if "django_anonymous_page_cache" not in query["sql"] and "django_cache" not in query["sql"]
    ]


def _reset() -> None:
    clear_all_read_caches()
    views._sitemap_xml.cache_clear()
    caches["default"].clear()
    reset_page_cache_state()


@override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True)
class AcademySitemapPageCacheTests(TestCase):
    def setUp(self) -> None:
        super().setUp()
        _clear_academy()
        fixture.publish()
        _reset()

    def tearDown(self) -> None:
        _reset()
        super().tearDown()

    def test_the_sitemap_is_a_reviewed_count_free_page_of_the_content_family(self) -> None:
        self.assertIn(VIEW, CACHEABLE_VIEWS)
        self.assertNotIn(VIEW, ANONYMOUS_BYPASS_ALLOWED)
        self.assertIn(VIEW, COUNT_FREE_VIEWS)
        self.assertEqual(view_families(VIEW), (CONTENT_FAMILY,))

    def test_a_warm_anonymous_hit_runs_no_statement(self) -> None:
        first = self.client.get(SITEMAP)
        self.assertEqual(first.status_code, 200)
        self.assertEqual(first["Content-Type"], "application/xml; charset=utf-8")
        with CaptureQueriesContext(connection) as captured:
            second = self.client.get(SITEMAP)
        self.assertEqual(second.headers.get("X-Page-Cache"), "HIT")
        self.assertEqual(_non_cache_statements(captured), [])
        self.assertEqual(second.content, first.content)

    def test_a_cold_render_reads_no_table_outside_the_content_family(self) -> None:
        family_by_table: dict[str, str] = {}
        for model in apps.get_models(include_auto_created=True):
            family = _write_family(model)
            if family is not None and _write_kind(model) != "private":
                family_by_table[model._meta.db_table] = family
        with CaptureQueriesContext(connection) as captured:
            response = self.client.get(SITEMAP)
        self.assertEqual(response.status_code, 200)
        tables: set[str] = set()
        for query in captured.captured_queries:
            tables.update(re.findall(r'(?:FROM|JOIN)\s+"([a-z0-9_]+)"', query["sql"]))
        read = {family_by_table[t] for t in tables if t in family_by_table}
        self.assertLessEqual(read, set(view_families(VIEW)), tables)

    def test_a_registration_or_event_write_keeps_the_stored_sitemap(self) -> None:
        self.client.get(SITEMAP)
        for label in ("courses.courseregistration", "events.event", "courses.homework"):
            with self.subTest(model=label):
                with self.captureOnCommitCallbacks(execute=True):
                    _handle_model_write(sender=apps.get_model(label))
                self.assertEqual(self.client.get(SITEMAP).headers.get("X-Page-Cache"), "HIT")


@override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=False)
class AcademySitemapBodyCacheTests(TestCase):
    def setUp(self) -> None:
        super().setUp()
        _clear_academy()
        fixture.publish()
        _reset()

    def tearDown(self) -> None:
        _reset()
        super().tearDown()

    def test_a_repeat_miss_reuses_the_body_without_scanning_lastmods(self) -> None:
        with patch("academy.views._page_lastmods", wraps=views._page_lastmods) as lastmods:
            first = self.client.get(SITEMAP)
            with CaptureQueriesContext(connection) as captured:
                second = self.client.get(SITEMAP)
        self.assertEqual(lastmods.call_count, 1)
        self.assertEqual(second.content, first.content)
        self.assertFalse(
            [sql for sql in _non_cache_statements(captured) if "content_kind" in sql],
            "a repeat render must not scan the synced Academy rows",
        )

    def test_a_sync_moves_the_stamp_and_rebuilds_the_body(self) -> None:
        before = self.client.get(SITEMAP).content.decode()
        self.assertIn("/academy/faq/", before)
        pages = fixture.pages_copy()
        pages["faq"][0]["noindex"] = True
        _clear_academy()
        fixture.publish(fixture.academy_tree(pages=pages))
        after = self.client.get(SITEMAP).content.decode()
        self.assertNotIn("<loc>https://datatalks.club/academy/faq/</loc>", after)

    def test_an_emptied_academy_answers_404_again(self) -> None:
        self.assertEqual(self.client.get(SITEMAP).status_code, 200)
        _clear_academy()
        self.assertEqual(self.client.get(SITEMAP).status_code, 404)
        self.assertFalse(SyncedDocument.objects.filter(content_kind="academy_page").exists())
