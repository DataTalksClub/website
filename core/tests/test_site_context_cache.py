"""Tests for site_context nav/announcement caching, stamp TTL guards, and DB connection reuse."""

from __future__ import annotations

from unittest import mock

from community_base.config.models import Setting as PackageSetting
from community_base.content_sync.models import ContentSource
from community_base.knowledge_base.models import SECTION_DOCS, SECTION_WIKI, KnowledgeBasePage
from django.core.cache import caches
from django.db.backends.base.base import BaseDatabaseWrapper
from django.test import SimpleTestCase, TestCase

from content import catalogue, docs_reader, wiki_reader
from content.models import SyncedDocument
from core import ttl_cache
from core.models import SiteNavigationEntry, SiteNavigationMenu
from core.navigation import default_navigation_menu, public_primary_navigation
from core.site_settings import (
    ANNOUNCEMENT_ENABLED_KEY,
    ANNOUNCEMENT_MESSAGE_KEY,
    public_announcement,
    update_site_settings,
)
from events.queries import _published_records_stamp


class SiteContextCacheTests(TestCase):
    def test_public_announcement_caches_and_invalidates_on_write_and_ttl(self) -> None:
        clock = {"now": 100.0}
        with mock.patch.object(ttl_cache, "_monotonic", lambda: clock["now"]):
            with self.assertNumQueries(2):
                self.assertIsNone(public_announcement())

            with self.assertNumQueries(0):
                self.assertIsNone(public_announcement())

            update_site_settings(
                updates=[
                    {"key": ANNOUNCEMENT_ENABLED_KEY, "value": True, "expected_revision": 0},
                    {
                        "key": ANNOUNCEMENT_MESSAGE_KEY,
                        "value": "Maintenance window",
                        "expected_revision": 0,
                    },
                ],
                source="studio",
                idempotency_key="ann-cache-1",
                actor_ref="user:1",
            )
            with self.assertNumQueries(2):
                self.assertEqual(public_announcement(), {"message": "Maintenance window"})

            # Direct ORM write on PackageSetting also invalidates via post_save.
            setting = PackageSetting.objects.get(key=ANNOUNCEMENT_MESSAGE_KEY)
            setting.value = "Updated banner"
            setting.save()
            with self.assertNumQueries(2):
                self.assertEqual(public_announcement(), {"message": "Updated banner"})

            # Past TTL, the process-local entry expires and refills from the
            # shared tier (``CACHES["default"]``), not from the database.
            clock["now"] += ttl_cache.DEFAULT_TTL_SECONDS + 0.1
            with self.assertNumQueries(0):
                self.assertEqual(public_announcement(), {"message": "Updated banner"})

    def test_public_primary_navigation_caches_and_invalidates_on_write_and_ttl(self) -> None:
        clock = {"now": 200.0}
        with mock.patch.object(ttl_cache, "_monotonic", lambda: clock["now"]):
            with self.assertNumQueries(1):
                initial = public_primary_navigation()
            self.assertTrue(initial)

            with self.assertNumQueries(0):
                self.assertEqual(public_primary_navigation(), initial)

            menu = SiteNavigationMenu.objects.create(key="primary", source="studio", revision=1)
            default_entry = default_navigation_menu()["entries"][0]
            SiteNavigationEntry.objects.create(
                menu=menu,
                key=default_entry["key"],
                label="Custom Events",
                target=default_entry["target"],
                position=1,
                visible=True,
            )
            with self.assertNumQueries(2):
                updated = public_primary_navigation()
            self.assertEqual(updated[0]["label"], "Custom Events")

            with self.assertNumQueries(0):
                self.assertEqual(public_primary_navigation()[0]["label"], "Custom Events")

            # Past TTL, the process-local entry refills from the shared tier.
            clock["now"] += ttl_cache.DEFAULT_TTL_SECONDS + 0.1
            with self.assertNumQueries(0):
                self.assertEqual(public_primary_navigation()[0]["label"], "Custom Events")


class StampTTLGuardTests(TestCase):
    def test_synced_stamp_and_published_records_stamp_reuse_within_ttl_and_invalidate(self) -> None:
        clock = {"now": 300.0}
        source, _ = ContentSource.objects.get_or_create(
            slug=catalogue.EDITORIAL_SOURCE_SLUG,
            defaults={"is_enabled": True},
        )
        with (
            mock.patch.object(ttl_cache, "_monotonic", lambda: clock["now"]),
            mock.patch.object(ttl_cache, "_wall_clock", lambda: clock["now"]),
        ):
            with self.assertNumQueries(1):
                first = catalogue.synced_stamp(catalogue.EDITORIAL_SOURCE_SLUG)
            with self.assertNumQueries(0):
                self.assertEqual(catalogue.synced_stamp(catalogue.EDITORIAL_SOURCE_SLUG), first)

            SyncedDocument.objects.create(
                source=source,
                content_kind="podcast_platforms",
                stable_key="podcast-platforms-test",
                source_path="platforms.yaml",
                checksum="0" * 64,
                record={"platforms": []},
                is_published=True,
            )
            with self.assertNumQueries(1):
                second = catalogue.synced_stamp(catalogue.EDITORIAL_SOURCE_SLUG)
            self.assertNotEqual(second, first)

            # Past the worker copy's TTL the shared entry still answers ...
            clock["now"] += ttl_cache.DEFAULT_TTL_SECONDS + 0.1
            with self.assertNumQueries(0):
                self.assertEqual(catalogue.synced_stamp(catalogue.EDITORIAL_SOURCE_SLUG), second)
            # ... and once the backend expires the shared entry one worker reads again.
            clock["now"] += ttl_cache.TIERED_SHARED_TTL_SECONDS
            caches["default"].clear()
            with self.assertNumQueries(1):
                self.assertEqual(catalogue.synced_stamp(catalogue.EDITORIAL_SOURCE_SLUG), second)

            # _published_records_stamp also reuses its aggregates within the TTL:
            # the six table stamps in one statement (the people stamp shares the
            # editorial source already warmed above when both live in dtc-content).
            expected_queries = (
                1 if catalogue.PEOPLE_SOURCE_SLUG == catalogue.EDITORIAL_SOURCE_SLUG else 2
            )
            with self.assertNumQueries(expected_queries):
                events_stamp = _published_records_stamp()
            with self.assertNumQueries(0):
                self.assertEqual(_published_records_stamp(), events_stamp)

    def test_wiki_and_docs_stamps_reuse_within_ttl_and_invalidate(self) -> None:
        clock = {"now": 400.0}
        wiki_source, _ = ContentSource.objects.get_or_create(
            slug=wiki_reader.WIKI_SOURCE_SLUG,
            defaults={"is_enabled": True},
        )
        docs_source, _ = ContentSource.objects.get_or_create(
            slug=docs_reader.DOCS_ENGINE_SOURCE_SLUG,
            defaults={"is_enabled": True},
        )
        with mock.patch.object(ttl_cache, "_monotonic", lambda: clock["now"]):
            with self.assertNumQueries(1):
                wiki_first = wiki_reader.wiki_sync_stamp()
            with self.assertNumQueries(0):
                self.assertEqual(wiki_reader.wiki_sync_stamp(), wiki_first)

            with self.assertNumQueries(1):
                docs_first = docs_reader.docs_sync_stamp()
            with self.assertNumQueries(0):
                self.assertEqual(docs_reader.docs_sync_stamp(), docs_first)

            KnowledgeBasePage.objects.create(
                source=wiki_source,
                section=SECTION_WIKI,
                slug="intro",
                public_path="/wiki/intro",
                title="Intro",
                status="published",
            )
            with self.assertNumQueries(1):
                wiki_second = wiki_reader.wiki_sync_stamp()
            self.assertNotEqual(wiki_second, wiki_first)

            KnowledgeBasePage.objects.create(
                source=docs_source,
                section=SECTION_DOCS,
                slug="getting-started",
                public_path="/docs/getting-started",
                title="Getting Started",
                status="published",
            )
            clock["now"] += ttl_cache.DEFAULT_TTL_SECONDS + 0.1
            with self.assertNumQueries(1):
                docs_second = docs_reader.docs_sync_stamp()
            self.assertNotEqual(docs_second, docs_first)


class DatabaseReconnectTests(SimpleTestCase):
    def test_warm_connection_skips_health_check_and_reconnects_after_error(self) -> None:
        fake_conn = mock.MagicMock(spec=BaseDatabaseWrapper)
        fake_conn.connection = object()
        fake_conn.settings_dict = {"AUTOCOMMIT": True}
        fake_conn.get_autocommit.return_value = True
        fake_conn.close_at = None
        fake_conn.health_check_enabled = False
        fake_conn.health_check_done = False
        fake_conn.errors_occurred = False
        fake_conn.is_usable.return_value = True

        # Warm connection with health checks disabled does not call is_usable().
        BaseDatabaseWrapper.close_if_unusable_or_obsolete(fake_conn)
        BaseDatabaseWrapper.close_if_health_check_failed(fake_conn)
        fake_conn.is_usable.assert_not_called()
        fake_conn.close.assert_not_called()

        # After a dropped-server error, close_if_unusable_or_obsolete drops the dead socket.
        fake_conn.errors_occurred = True
        fake_conn.is_usable.return_value = False
        BaseDatabaseWrapper.close_if_unusable_or_obsolete(fake_conn)
        fake_conn.is_usable.assert_called_once()
        fake_conn.close.assert_called_once()
