"""Tests that SyncedDocument catalogue lists read metadata without full JSONB bodies."""

from __future__ import annotations

import hashlib

from community_base.content_sync.models import ContentSource as EngineContentSource
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext

from content import catalogue
from content.catalogue_metadata import METADATA_SPLIT_KINDS
from content.models import SyncedDocument


def _checksum(seed: str) -> str:
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()


class SyncedDocumentMetadataSplitTests(TestCase):
    def setUp(self) -> None:
        super().setUp()
        for fn in (
            catalogue._synced_records,
            catalogue._synced_editorial,
            catalogue._synced_full_record_by_slug,
            catalogue._synced_full_record_by_path,
            catalogue._synced_editorial_detail,
            catalogue._synced_collection_counts,
            catalogue._people,
        ):
            fn.cache_clear()
        self.editorial, _ = EngineContentSource.objects.get_or_create(
            slug=catalogue.EDITORIAL_SOURCE_SLUG,
            defaults={
                "repo_name": "DataTalksClub/content",
                "is_enabled": True,
            },
        )
        self.people_source, _ = EngineContentSource.objects.get_or_create(
            slug=catalogue.PEOPLE_SOURCE_SLUG,
            defaults={
                "repo_name": "DataTalksClub/datatalksclub.github.io",
                "is_enabled": True,
            },
        )
        SyncedDocument.objects.create(
            source=self.people_source,
            content_kind="people",
            stable_key="alexey",
            slug="alexey",
            title="Alexey Grigorev",
            public_path="/people/alexey.html",
            source_path="_people/alexey.md",
            checksum=_checksum("alexey"),
            record={
                "slug": "alexey",
                "title": "Alexey Grigorev",
                "public_path": "/people/alexey.html",
                "blocks": [{"type": "paragraph", "text": "Long bio text."}],
            },
            is_published=True,
        )
        SyncedDocument.objects.create(
            source=self.editorial,
            content_kind="article",
            stable_key="guide",
            slug="guide",
            title="Data Guide",
            public_path="/blog/guide.html",
            source_path="_posts/guide.md",
            checksum=_checksum("guide"),
            record={
                "slug": "guide",
                "title": "Data Guide",
                "published": "2026-12-01",
                "public_path": "/blog/guide.html",
                "authors": ["alexey"],
                "blocks": [
                    {"type": "paragraph", "text": "See [roadmap](/wiki/data-engineer-roadmap)."}
                ],
            },
            is_published=True,
        )
        SyncedDocument.objects.create(
            source=self.editorial,
            content_kind="podcast",
            stable_key="ep-1",
            slug="ep-1",
            title="Episode One",
            public_path="/podcast/s01/e01-ep-1",
            source_path="_podcast/ep-1.md",
            checksum=_checksum("ep-1"),
            record={
                "slug": "ep-1",
                "title": "Episode One",
                "season": 1,
                "episode": 1,
                "published": "2026-12-02",
                "public_path": "/podcast/s01/e01-ep-1",
                "guests": ["alexey"],
                "links": {},
                "transcript": [{"sec": 1800, "line": "Full transcript text."}],
                "transcript_provenance": {"source": "yt"},
            },
            is_published=True,
        )
        SyncedDocument.objects.create(
            source=self.editorial,
            content_kind="book",
            stable_key="2026-12-01-ml-book",
            slug="2026-12-01-ml-book",
            title="ML Book",
            public_path="/books/ml-book.html",
            source_path="_books/2026-12-01-ml-book.md",
            checksum=_checksum("ml-book"),
            record={
                "slug": "2026-12-01-ml-book",
                "title": "ML Book",
                "published": "2026-12-01",
                "public_path": "/books/ml-book.html",
                "authors": ["alexey"],
                "summary": "A concise summary.",
                "archive": [
                    {
                        "name": "reader",
                        "text": "Question?",
                        "replies": [{"name": "alexey", "text": "Answer."}],
                    }
                ],
            },
            is_published=True,
        )

    def test_list_and_count_queries_read_catalogue_metadata_without_record_column(self) -> None:
        with CaptureQueriesContext(connection) as ctx:
            counts = catalogue.collection_counts()
            articles = catalogue.articles()
            podcasts = catalogue.podcasts()
            books = catalogue.books()

        self.assertEqual(counts["articles"], len(articles))
        self.assertEqual(counts["podcasts"], len(podcasts))
        self.assertEqual(counts["books"], len(books))
        self.assertGreaterEqual(counts["transcripts"], 1)

        by_article = {a["slug"]: a for a in articles}
        by_podcast = {p["slug"]: p for p in podcasts}
        by_book = {b["slug"]: b for b in books}

        self.assertNotIn("blocks", by_article["guide"])
        self.assertEqual(by_article["guide"]["cited_paths"], ["/wiki/data-engineer-roadmap"])
        self.assertNotIn("transcript", by_podcast["ep-1"])
        self.assertNotIn("transcript_provenance", by_podcast["ep-1"])
        self.assertTrue(by_podcast["ep-1"]["has_transcript"])
        self.assertEqual(by_podcast["ep-1"]["transcript_minutes"], 30)
        self.assertNotIn("archive", by_book["2026-12-01-ml-book"])
        self.assertEqual(by_book["2026-12-01-ml-book"]["answered_count"], 1)

        synced_queries = [q["sql"] for q in ctx if "content_synceddocument" in q["sql"]]
        self.assertTrue(synced_queries)
        for sql in synced_queries:
            if '"people"' not in sql and "people" not in sql:
                self.assertNotIn('"record"', sql)

    def test_detail_lookups_return_full_bodies_and_transcripts(self) -> None:
        article = catalogue.article("guide")
        self.assertIsNotNone(article)
        assert article is not None
        self.assertEqual(len(article["blocks"]), 1)

        podcast = catalogue.podcast("ep-1")
        self.assertIsNotNone(podcast)
        assert podcast is not None
        self.assertEqual(len(podcast["transcript"]), 1)

        book = catalogue.book_at("/books/ml-book.html")
        self.assertIsNotNone(book)
        assert book is not None
        self.assertEqual(len(book["archive"]), 1)
        self.assertEqual(book["answered_count"], 1)

        person = catalogue.person("alexey")
        self.assertIsNotNone(person)
        assert person is not None
        self.assertEqual(len(person["blocks"]), 1)
        self.assertTrue(person["relationships"])

    def test_cold_home_blog_and_podcast_renders_skip_full_record_column(self) -> None:
        for path, expected_text in (
            ("/", "Data Guide"),
            ("/blog", "Data Guide"),
            ("/podcast", "Podcast"),
        ):
            with self.subTest(path=path):
                for fn in (
                    catalogue._synced_records,
                    catalogue._synced_editorial,
                    catalogue._synced_full_record_by_slug,
                    catalogue._synced_full_record_by_path,
                    catalogue._synced_editorial_detail,
                    catalogue._synced_collection_counts,
                    catalogue._people,
                ):
                    fn.cache_clear()
                with CaptureQueriesContext(connection) as ctx:
                    response = self.client.get(path)
                self.assertEqual(response.status_code, 200)
                self.assertContains(response, expected_text)
                editorial_queries = [
                    q["sql"]
                    for q in ctx
                    if "content_synceddocument" in q["sql"]
                    and any(f"'{kind}'" in q["sql"] for kind in METADATA_SPLIT_KINDS)
                ]
                self.assertTrue(editorial_queries)
                for sql in editorial_queries:
                    self.assertNotIn('"record"', sql)
