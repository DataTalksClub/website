"""Tests that SyncedDocument catalogue lists read metadata without full JSONB bodies."""

from __future__ import annotations

import hashlib

from community_base.content_sync.models import ContentSource as EngineContentSource
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext

from content import catalogue, podcast_content, wiki_content, wiki_reader
from content.catalogue_metadata import METADATA_SPLIT_KINDS, transcript_chapters_from_entries
from content.models import SyncedDocument


def _clear_caches() -> None:
    for fn in (
        catalogue._synced_records,
        catalogue._synced_editorial,
        catalogue._synced_full_record_by_slug,
        catalogue._synced_full_record_by_path,
        catalogue._synced_editorial_detail,
        catalogue._synced_collection_counts,
        catalogue._people,
        podcast_content._ordered_published_podcasts,
        podcast_content._published_detail_navigation,
        podcast_content._published_podcasts_by_slug,
        podcast_content._cached_detail_episode_from_metadata,
        podcast_content._cached_detail_episode,
        wiki_content._published_episode_graph_index,
        wiki_content._published_episode_concepts,
        wiki_content._published_related_index,
        wiki_content._cached_related_matches,
        wiki_reader._wiki_state,
        wiki_reader._wiki_by_slug,
        wiki_reader._wiki_by_path,
    ):
        fn.cache_clear()


def _checksum(seed: str) -> str:
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()


class SyncedDocumentMetadataSplitTests(TestCase):
    def tearDown(self) -> None:
        _clear_caches()
        super().tearDown()

    def setUp(self) -> None:
        super().setUp()
        _clear_caches()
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

    def test_cold_podcast_detail_skips_full_record_and_matches_full_render(self) -> None:
        SyncedDocument.objects.create(
            source=self.editorial,
            content_kind="podcast",
            stable_key="ep-2",
            slug="ep-2",
            title="Episode Two",
            public_path="/podcast/s99/e02-ep-2",
            source_path="_podcast/ep-2.md",
            checksum=_checksum("ep-2"),
            record={
                "slug": "ep-2",
                "title": "Episode Two",
                "description": "A rich episode description.",
                "summary": "Paragraph one.\n\nParagraph two.",
                "season": 99,
                "episode": 2,
                "published": "2026-12-03",
                "public_path": "/podcast/s99/e02-ep-2",
                "guests": ["alexey"],
                "video": {"provider": "youtube", "id": "dQw4w9WgXcQ"},
                "audio_url": "https://anchor.fm/s/1234/podcast/play/5678/ep.mp3",
                "duration_seconds": 1820,
                "links": {"youtube": "https://www.youtube.com/watch?v=dQw4w9WgXcQ"},
                "transcript": [
                    {"header": "Introduction"},
                    {"sec": 0, "time": "0:00", "who": "Alexey", "line": "Welcome everyone."},
                    {"sec": 60, "who": "Guest", "line": "Thanks for having me."},
                    {"header": "Deep Dive"},
                    {"sec": 600, "time": "10:00", "who": "Alexey", "line": "Let us dive in."},
                    {"sec": 1800, "time": "30:00", "who": "Guest", "line": "Wrapping up."},
                ],
                "transcript_provenance": {"source": "yt"},
            },
            is_published=True,
        )
        _clear_caches()
        # Warm only the catalogue lists and wiki graph (as gunicorn post_worker_init does).
        podcasts = catalogue.podcasts()
        catalogue.wiki_graph()
        meta_record = next(item for item in podcasts if item["slug"] == "ep-2")
        self.assertIn("transcript_chapters", meta_record)
        self.assertEqual(meta_record["transcript_max_seconds"], 1800)
        self.assertEqual(
            [ch["label"] for ch in meta_record["transcript_chapters"]],
            ["Introduction", "Deep Dive"],
        )

        # Compare episode_view from metadata vs full record: identical chapters,
        # has_transcript, and audio clock alignment.
        full_record = catalogue.podcast("ep-2")
        self.assertIsNotNone(full_record)
        assert full_record is not None
        meta_view = podcast_content.episode_view(
            meta_record,
            people_by_slug=catalogue.chip_people_by_slug(),
            resource_podcast_records=podcasts,
        )
        full_view = podcast_content.episode_view(
            full_record,
            people_by_slug=catalogue.chip_people_by_slug(),
            resource_podcast_records=podcasts,
        )
        self.assertEqual(meta_view.has_transcript, full_view.has_transcript)
        self.assertEqual(meta_view.timestamp_entries, full_view.timestamp_entries)
        self.assertEqual(meta_view.audio, full_view.audio)

        # Render cold episode detail GET (catalogue warm, detail caches cold):
        # must issue zero full-record DB queries for podcast.
        podcast_content._cached_detail_episode_from_metadata.cache_clear()
        podcast_content._cached_detail_episode.cache_clear()
        catalogue._synced_full_record_by_slug.cache_clear()
        catalogue._synced_editorial_detail.cache_clear()
        with CaptureQueriesContext(connection) as ctx:
            meta_response = self.client.get("/podcast/s99/e02-ep-2")
        self.assertEqual(meta_response.status_code, 200)
        self.assertContains(meta_response, "Read the transcript")
        self.assertContains(meta_response, "Deep Dive")
        self.assertContains(meta_response, "10 min")
        self.assertContains(meta_response, "20 min")
        # A cold people-chip projection reads a few JSON keys of ``people`` rows;
        # what this guards is a podcast row's full record, so only those count.
        podcast_record_queries = [
            q["sql"]
            for q in ctx
            if "content_synceddocument" in q["sql"]
            and '"record"' in q["sql"]
            and "'podcast'" in q["sql"]
        ]
        self.assertEqual(podcast_record_queries, [])

        # Verify rendered HTML matches rendering with the full record byte-for-byte.
        from django.test import RequestFactory

        from content.public_views import _render_podcast_detail

        request = RequestFactory().get("/podcast/s99/e02-ep-2")
        request.user = type("Anon", (), {"is_authenticated": False})()
        meta_html = _render_podcast_detail(request, meta_record).content
        full_html = _render_podcast_detail(request, full_record).content
        self.assertEqual(meta_html, full_html)

    def test_malformed_transcript_omits_precomputed_chapters_and_falls_back_to_full_record(
        self,
    ) -> None:
        from django.core.exceptions import ImproperlyConfigured

        bad_transcript = [
            {"header": "Broken", "line": "Cannot have both header and line"},
        ]
        self.assertIsNone(transcript_chapters_from_entries(bad_transcript))
        doc = SyncedDocument.objects.create(
            source=self.editorial,
            content_kind="podcast",
            stable_key="ep-malformed",
            slug="ep-malformed",
            title="Episode Malformed",
            public_path="/podcast/s99/e03-ep-malformed",
            source_path="_podcast/ep-malformed.md",
            checksum=_checksum("ep-malformed"),
            record={
                "slug": "ep-malformed",
                "title": "Episode Malformed",
                "description": "Episode with malformed transcript.",
                "season": 99,
                "episode": 3,
                "published": "2026-12-04",
                "public_path": "/podcast/s99/e03-ep-malformed",
                "guests": ["alexey"],
                "transcript": bad_transcript,
            },
            is_published=True,
        )
        self.assertTrue(doc.catalogue_metadata["has_transcript"])
        self.assertNotIn("transcript_chapters", doc.catalogue_metadata)

        _clear_caches()
        catalogue.podcasts()
        catalogue.wiki_graph()
        with CaptureQueriesContext(connection) as ctx, self.assertRaises(ImproperlyConfigured):
            self.client.get("/podcast/s99/e03-ep-malformed")
        podcast_record_queries = [
            q["sql"] for q in ctx if "content_synceddocument" in q["sql"] and '"record"' in q["sql"]
        ]
        self.assertTrue(
            podcast_record_queries,
            "Expected fallback full-record query when transcript_chapters is absent",
        )

    def test_indexed_related_episodes_and_episode_graph_match_reference_scan(self) -> None:
        wiki_source, _ = EngineContentSource.objects.get_or_create(
            slug=catalogue.WIKI_SOURCE_SLUG,
            defaults={
                "repo_name": "DataTalksClub/wiki",
                "is_enabled": True,
            },
        )
        for ep_num, slug, published in (
            (10, "ep-alpha", "2026-12-05"),
            (11, "ep-beta", "2026-12-06"),
            (12, "ep-gamma", "2026-12-07"),
        ):
            SyncedDocument.objects.create(
                source=self.editorial,
                content_kind="podcast",
                stable_key=slug,
                slug=slug,
                title=f"Episode {slug}",
                public_path=f"/podcast/s99/e{ep_num}-{slug}",
                source_path=f"_podcast/{slug}.md",
                checksum=_checksum(slug),
                record={
                    "slug": slug,
                    "title": f"Episode {slug}",
                    "season": 99,
                    "episode": ep_num,
                    "published": published,
                    "public_path": f"/podcast/s99/e{ep_num}-{slug}",
                    "guests": ["alexey"],
                },
                is_published=True,
            )
        SyncedDocument.objects.update_or_create(
            source=wiki_source,
            public_path="/-/podwiki/wiki_graph",
            defaults={
                "content_kind": "wiki_graph",
                "stable_key": "$wiki_graph",
                "slug": "wiki_graph",
                "title": "Wiki graph",
                "source_path": "graph/graph.json",
                "checksum": _checksum("wiki-graph-indexed"),
                "record": {
                    "nodes": [
                        {
                            "id": "podcast:ep-alpha",
                            "label": "Episode ep-alpha",
                            "title": "Episode ep-alpha",
                            "type": "podcast",
                            "url": "/podcast/s99/e10-ep-alpha",
                            "source_url": "/podcast/s99/e10-ep-alpha",
                        },
                        {
                            "id": "podcast:ep-beta",
                            "label": "Episode ep-beta",
                            "title": "Episode ep-beta",
                            "type": "podcast",
                            "url": "/podcast/s99/e11-ep-beta",
                            "source_url": "/podcast/s99/e11-ep-beta",
                        },
                        {
                            "id": "podcast:ep-gamma",
                            "label": "Episode ep-gamma",
                            "title": "Episode ep-gamma",
                            "type": "podcast",
                            "url": "/podcast/s99/e12-ep-gamma",
                            "source_url": "/podcast/s99/e12-ep-gamma",
                        },
                        {
                            "id": "wiki:mlops-indexed-test",
                            "label": "MLOps",
                            "title": "MLOps",
                            "type": "wiki",
                            "url": "/wiki/mlops-indexed-test",
                            "source_url": "/wiki/mlops-indexed-test",
                        },
                        {
                            "id": "wiki:evals-indexed-test",
                            "label": "Evals",
                            "title": "Evals",
                            "type": "wiki",
                            "url": "/wiki/evals-indexed-test",
                            "source_url": "/wiki/evals-indexed-test",
                        },
                    ],
                    "links": [
                        {
                            "source": "wiki:mlops-indexed-test",
                            "target": "podcast:ep-alpha",
                            "kind": "wiki-chip",
                            "weight": 2,
                        },
                        {
                            "source": "wiki:evals-indexed-test",
                            "target": "podcast:ep-alpha",
                            "kind": "wiki-chip",
                            "weight": 3,
                        },
                        {
                            "source": "wiki:mlops-indexed-test",
                            "target": "podcast:ep-beta",
                            "kind": "wiki-chip",
                            "weight": 2,
                        },
                        {
                            "source": "wiki:evals-indexed-test",
                            "target": "podcast:ep-beta",
                            "kind": "wiki-chip",
                            "weight": 1,
                        },
                        {
                            "source": "wiki:mlops-indexed-test",
                            "target": "podcast:ep-gamma",
                            "kind": "wiki-chip",
                            "weight": 1,
                        },
                    ],
                },
                "is_published": True,
            },
        )

        _clear_caches()
        podcasts = {item["slug"]: item for item in catalogue.podcasts()}
        alpha = podcasts["ep-alpha"]

        indexed_matches = wiki_content.related_episode_matches(alpha, limit=5)
        reference_matches = wiki_content._related_episode_matches(alpha, limit=5)
        self.assertEqual(indexed_matches, reference_matches)
        self.assertEqual([m.slug for m in indexed_matches], ["ep-beta", "ep-gamma"])

        graph = wiki_content.episode_graph(alpha)
        self.assertEqual(graph.state, "available")
        self.assertEqual(len(graph.neighbors), 2)

        by_path = wiki_reader.wiki_pages_by_path()
        self.assertTrue(by_path)
        self.assertEqual(
            by_path,
            {str(page["public_path"]): page for page in wiki_reader.wiki_pages()},
        )
        self.assertIs(wiki_reader.wiki_pages_by_path(), by_path)
