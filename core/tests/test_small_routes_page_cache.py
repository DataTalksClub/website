"""Small public routes served from the shared caches (intake 3d5da444).

* ``/feed.xml`` rendered ten article bodies (Markdown and the sanitizer) on
  every request; it is now a page-cache entry with ETag/304.
* ``/sitemaps/<section>.xml`` re-rendered on every registration and on any
  course or event write; each section now depends only on what it lists.
* ``/resources`` pages are count-free and read their override on the standby.
* ``/wiki/search`` reads the wiki sync stamp from the shared cache.
"""

from __future__ import annotations

import re
import time
from typing import Any
from unittest.mock import patch

from django.apps import apps
from django.core.cache import caches
from django.db import connection
from django.test import Client, TestCase, override_settings
from django.test.utils import CaptureQueriesContext

from content import catalogue
from content.tests.test_public_page_query_budgets import _drop_process_caches
from core.page_cache import (
    CACHEABLE_VIEWS,
    CONTENT_FAMILY,
    COUNT_FREE_VIEWS,
    FAMILIES,
    SECTION_SITEMAP_FAMILIES,
    _handle_model_write,
    _write_family,
    _write_kind,
    reset_page_cache_state,
    view_families,
)
from test_support.cache_clearing import clear_all_read_caches

FEED = "/feed.xml"
SECTION_SITEMAP = "content.public_views.section_sitemap"


def _non_cache_statements(captured: CaptureQueriesContext) -> list[str]:
    """Statements other than the page cache's own table (Redis in production)."""

    return [
        query["sql"]
        for query in captured.captured_queries
        if "django_anonymous_page_cache" not in query["sql"] and "django_cache" not in query["sql"]
    ]


class _PageCacheCase(TestCase):
    def setUp(self) -> None:
        super().setUp()
        _drop_process_caches()
        reset_page_cache_state()

    def tearDown(self) -> None:
        reset_page_cache_state()
        super().tearDown()

    def _is_hit(self, path: str, client: Client | None = None, **extra: Any) -> bool:
        response = (client or self.client).get(path, **extra)
        self.assertEqual(response.status_code, 200, path)
        return response.headers.get("X-Page-Cache") == "HIT"

    def _store(self, *paths: str) -> None:
        for path in paths:
            self.client.get(path)
            self.assertTrue(self._is_hit(path), path)

    def _commit_write(self, label: str) -> None:
        with self.captureOnCommitCallbacks(execute=True):
            _handle_model_write(sender=apps.get_model(label))

    def _later(self, seconds: float = 600.0) -> Any:
        """Look up pages as if ``seconds`` had passed (past the count freshness window)."""

        return patch("core.page_cache.time.time", return_value=time.time() + seconds)


@override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True)
class FeedPageCacheTests(_PageCacheCase):
    def test_feed_is_a_reviewed_count_free_page_of_the_content_family(self) -> None:
        self.assertIn("content.feeds.site_feed", CACHEABLE_VIEWS)
        self.assertIn("content.feeds.site_feed", COUNT_FREE_VIEWS)
        # The feed renders synced articles: only a content write moves it.
        self.assertEqual(view_families("content.feeds.site_feed"), (CONTENT_FAMILY,))

    def test_repeat_request_is_a_hit_with_no_statement_and_no_markdown(self) -> None:
        first = self.client.get(FEED)
        self.assertEqual(first.status_code, 200)
        self.assertNotIn("X-Page-Cache", first.headers)
        self.assertTrue(first["Content-Type"].startswith("application/atom+xml"))
        with (
            patch("content.feeds.prose_sections") as prose,
            patch("content.feeds.render_to_string") as render,
            CaptureQueriesContext(connection) as captured,
        ):
            second = self.client.get(FEED)
        self.assertEqual(second.headers.get("X-Page-Cache"), "HIT")
        self.assertEqual(_non_cache_statements(captured), [])
        prose.assert_not_called()
        render.assert_not_called()
        self.assertEqual(second.content, first.content)

    def test_cached_body_is_byte_identical_to_an_uncached_render(self) -> None:
        self.client.get(FEED)
        hit = self.client.get(FEED)
        self.assertEqual(hit.headers.get("X-Page-Cache"), "HIT")
        with override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=False):
            _drop_process_caches()
            uncached = self.client.get(FEED)
        self.assertNotIn("X-Page-Cache", uncached.headers)
        self.assertEqual(hit.content, uncached.content)
        self.assertEqual(hit["Content-Type"], uncached["Content-Type"])

    def test_an_article_change_refreshes_the_stored_feed(self) -> None:
        from content.models import SyncedDocument
        from core.public_page_refresh import refresh_stale_pending

        self._store(FEED)
        article = SyncedDocument.objects.filter(public_path__startswith="/blog/").first()
        self.assertIsNotNone(article, "fixture catalogue needs an article")
        assert article is not None
        with self.captureOnCommitCallbacks(execute=True):
            article.save()
        # The orphaned entry is served stale while the worker re-renders it
        # (intake 60469e10), and the next request after that is a fresh hit.
        stale = self.client.get(FEED)
        self.assertEqual(stale.status_code, 200)
        self.assertEqual(stale.headers.get("X-Page-Cache"), "STALE")
        self.assertEqual(refresh_stale_pending().refreshed, 1)
        self.assertTrue(self._is_hit(FEED))

    def test_a_registration_or_course_or_event_write_keeps_the_feed(self) -> None:
        self._store(FEED)
        for label in ("courses.courseregistration", "events.event", "courses.homework"):
            self._commit_write(label)
        with self._later():
            self.assertTrue(self._is_hit(FEED))


@override_settings(
    ALLOWED_HOSTS=["datatalks.club"],
    NOINDEX=False,
    APEX_CUTOVER_ENABLED=True,
    ANONYMOUS_PAGE_CACHE_ENABLED=True,
)
class FeedConditionalRequestTests(_PageCacheCase):
    def get(self, **extra: Any) -> Any:
        return Client().get(FEED, HTTP_HOST="datatalks.club", secure=True, **extra)

    def test_a_conditional_request_gets_304(self) -> None:
        first = self.get()
        self.assertEqual(first.status_code, 200)
        etag = first["ETag"]
        self.assertIn("s-maxage=", first["Cache-Control"])
        self.assertIn("public", first["Cache-Control"])
        hit = self.get(HTTP_IF_NONE_MATCH=etag)
        self.assertEqual(hit.status_code, 304)
        self.assertEqual(hit["ETag"], etag)
        stored = self.get()
        self.assertEqual(stored.headers.get("X-Page-Cache"), "HIT")
        self.assertEqual(stored["ETag"], etag)
        self.assertEqual(stored.content, first.content)
        since = self.get(HTTP_IF_MODIFIED_SINCE=stored["Last-Modified"])
        self.assertEqual(since.status_code, 304)
        changed = self.get(HTTP_IF_NONE_MATCH='"another-version"')
        self.assertEqual(changed.status_code, 200)
        self.assertEqual(changed.content, first.content)


@override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True)
class SectionSitemapPageCacheTests(_PageCacheCase):
    def test_section_sitemaps_are_count_free(self) -> None:
        self.assertIn(SECTION_SITEMAP, COUNT_FREE_VIEWS)

    def test_a_registration_leaves_every_cached_section_in_place(self) -> None:
        paths = [f"/sitemaps/{section}.xml" for section in ("blog", "events", "courses", "main")]
        self._store(*paths)
        for label in ("courses.courseregistration", "events.eventregistration"):
            self._commit_write(label)
        with self._later():
            for path in paths:
                self.assertTrue(self._is_hit(path), path)

    def test_a_write_of_a_family_a_section_does_not_list_keeps_it(self) -> None:
        from core.public_page_refresh import refresh_stale_pending

        self._store("/sitemaps/blog.xml", "/sitemaps/events.xml", "/sitemaps/wiki.xml")
        self._commit_write("events.event")
        self.assertTrue(self._is_hit("/sitemaps/blog.xml"))
        self.assertTrue(self._is_hit("/sitemaps/wiki.xml"))
        # The orphaned events section is served stale until the worker
        # re-renders it (intake 60469e10).
        stale = self.client.get("/sitemaps/events.xml")
        self.assertEqual(stale.headers.get("X-Page-Cache"), "STALE")
        self.assertEqual(refresh_stale_pending().refreshed, 1)
        self._store("/sitemaps/events.xml")
        self._commit_write("courses.homework")
        self.assertTrue(self._is_hit("/sitemaps/events.xml"))
        self.assertTrue(self._is_hit("/sitemaps/blog.xml"))

    def test_a_gallery_enrichment_write_keeps_the_courses_section(self) -> None:
        # 10 Dec 2026: filed under ``courses``, an enrichment import's ~4,300
        # row commits in two hours re-rendered this section on every sweep.
        from core.page_cache import PROJECT_GALLERY_FAMILY, _write_family

        for label in ("courses.projectrepoenrichment", "courses.projectrepofacet"):
            with self.subTest(model=label):
                self.assertEqual(_write_family(apps.get_model(label)), PROJECT_GALLERY_FAMILY)
                self._store("/sitemaps/courses.xml")
                self._commit_write(label)
                self.assertTrue(self._is_hit("/sitemaps/courses.xml"))
        # Gallery pages opt in to the family (VIEW_FAMILIES), so they still refresh.
        self.assertIn(
            PROJECT_GALLERY_FAMILY,
            view_families("courses.views.site_project_gallery.site_project_gallery_view"),
        )

    def test_a_write_to_a_listed_model_refreshes_the_section(self) -> None:
        from core.public_page_refresh import refresh_stale_pending

        for label, path in (
            ("events.event", "/sitemaps/events.xml"),
            ("courses.homework", "/sitemaps/courses.xml"),
            ("courses.cohort", "/sitemaps/courses.xml"),
            ("content.synceddocument", "/sitemaps/blog.xml"),
        ):
            with self.subTest(model=label, path=path):
                self._store(path)
                self._commit_write(label)
                self.assertFalse(self._is_hit(path))
                refresh_stale_pending()
                self.assertTrue(self._is_hit(path))

    def test_each_section_reads_no_table_of_a_family_it_does_not_declare(self) -> None:
        """A cold render's SQL proves ``SECTION_SITEMAP_FAMILIES`` is complete."""

        family_by_table: dict[str, str] = {}
        for model in apps.get_models(include_auto_created=True):
            family = _write_family(model)
            if family is not None and _write_kind(model) != "private":
                family_by_table[model._meta.db_table] = family
        from content.sitemap_contract import SITEMAP_SECTIONS

        for section in SITEMAP_SECTIONS:
            if section == "academy":
                continue  # Its own view (academy.views.sitemap), not this one.
            with self.subTest(section=section):
                _drop_process_caches()
                clear_all_read_caches()
                caches["default"].clear()
                reset_page_cache_state()
                with CaptureQueriesContext(connection) as captured:
                    response = self.client.get(f"/sitemaps/{section}.xml")
                self.assertEqual(response.status_code, 200, section)
                tables: set[str] = set()
                for query in captured.captured_queries:
                    tables.update(re.findall(r'(?:FROM|JOIN)\s+"([a-z0-9_]+)"', query["sql"]))
                read = {family_by_table[t] for t in tables if t in family_by_table}
                declared = set(view_families(SECTION_SITEMAP, {"section": section}))
                self.assertLessEqual(read, declared, tables)

    def test_declared_sections_are_real_and_name_real_families(self) -> None:
        from content.sitemap_contract import SITEMAP_SECTIONS

        self.assertLessEqual(set(SECTION_SITEMAP_FAMILIES), set(SITEMAP_SECTIONS))
        for families in SECTION_SITEMAP_FAMILIES.values():
            self.assertLessEqual(set(families), set(FAMILIES))
        self.assertEqual(view_families(SECTION_SITEMAP, {"section": "unknown"}), FAMILIES)
        self.assertEqual(view_families(SECTION_SITEMAP), FAMILIES)


@override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True, DOWNLOADS_CATALOG_ENABLED=True)
class ResourcePagesTests(_PageCacheCase):
    def test_resource_pages_are_count_free(self) -> None:
        self.assertIn("accounts.views.downloads.downloads_index", COUNT_FREE_VIEWS)
        self.assertIn("accounts.views.downloads.download_detail", COUNT_FREE_VIEWS)

    def test_a_registration_keeps_the_stored_resource_pages(self) -> None:
        paths = ["/resources"]
        worksheets = catalogue.download_worksheets()
        if worksheets:
            paths.append(f"/resources/{worksheets[0]['slug']}")
        stored = []
        for path in paths:
            self.client.get(path)
            if self._is_hit(path):
                stored.append(path)
        self.assertIn("/resources", stored)
        self._commit_write("courses.courseregistration")
        with self._later():
            for path in stored:
                self.assertTrue(self._is_hit(path), path)

    def test_the_override_is_read_through_the_router_not_pinned_to_the_primary(self) -> None:
        from content.resource_page_settings import overrides_queryset

        with patch("django.db.router.db_for_read", return_value="replica") as routed:
            self.assertEqual(overrides_queryset().db, "replica")
            self.assertEqual(overrides_queryset().filter(slug="x").db, "replica")
        routed.assert_called()

    def test_a_write_refreshes_pages_once_the_standby_has_replayed_it(self) -> None:
        from content import resource_page_settings

        answers = iter([False, False, True])
        with (
            patch("core.db_router.primary_wal_lsn", return_value="0/16B3748"),
            patch(
                "core.db_router.replica_has_replayed", side_effect=lambda _lsn: next(answers)
            ) as replayed,
            patch("content.resource_page_settings.time.sleep"),
            patch.object(resource_page_settings, "invalidate_anonymous_page_cache") as invalidate,
        ):
            resource_page_settings._refresh_pages_after_replica_replay()
        self.assertEqual(replayed.call_count, 3)
        invalidate.assert_called_once_with(
            reason="content.resourcepagesettings", family=CONTENT_FAMILY
        )

    def test_without_a_standby_position_pages_refresh_at_once(self) -> None:
        from content import resource_page_settings

        with (
            patch("core.db_router.primary_wal_lsn", return_value=None),
            patch("core.db_router.replica_has_replayed") as replayed,
            patch.object(resource_page_settings, "invalidate_anonymous_page_cache") as invalidate,
        ):
            resource_page_settings._refresh_pages_after_replica_replay()
        replayed.assert_not_called()
        invalidate.assert_called_once()


class WikiSearchStampTests(TestCase):
    def setUp(self) -> None:
        super().setUp()
        _drop_process_caches()
        clear_all_read_caches()

    def test_search_runs_no_statement_when_the_stamp_is_in_the_shared_cache(self) -> None:
        from content import wiki_reader

        pages = wiki_reader.wiki_pages()
        self.assertTrue(pages, "fixture needs published wiki pages")
        term = str(pages[0]["title"]).split()[0]
        path = f"/wiki/search?q={term}"
        self.assertEqual(self.client.get(path).status_code, 200)
        self.assertEqual(self.client.get(path).status_code, 200)
        # Another worker: its own copy of the stamp is gone, the shared one is not.
        wiki_reader._WIKI_STAMP_CACHE.clear()
        with CaptureQueriesContext(connection) as captured:
            response = self.client.get(path)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(_non_cache_statements(captured), [])

    def test_the_stamp_is_shared_across_workers(self) -> None:
        from content import wiki_reader
        from core.ttl_cache import TieredTTLCache

        self.assertIsInstance(wiki_reader._WIKI_STAMP_CACHE, TieredTTLCache)
        first = wiki_reader.wiki_sync_stamp()
        wiki_reader._WIKI_STAMP_CACHE.clear()
        with CaptureQueriesContext(connection) as captured:
            self.assertEqual(wiki_reader.wiki_sync_stamp(), first)
        self.assertEqual(_non_cache_statements(captured), [])
