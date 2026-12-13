"""The database query service the public catalogue pages read.

The reviewed catalogue is loaded into every test database, so these tests assert
against real published rows. What they pin is the contract the pages depend on:
the stored editorial order, a lookup that misses rather than invents, and an
un-ingested database publishing nothing instead of raising.
"""

from __future__ import annotations

from community_base.content_sync.models import ContentSource as EngineContentSource
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext

from content import catalogue, wiki_reader
from content.models import ContentSource, SyncedDocument


class CatalogueReadTests(TestCase):
    def test_books_arrive_in_their_stored_editorial_order(self) -> None:
        # Built independently of catalogue.py's own sort (newest-published
        # first, slug descending as the tiebreak) so this is not the reader
        # agreeing with itself: books carry no stored position column, the
        # engine's synced rows are the only authority now (issue #384).
        stored = list(
            SyncedDocument.objects.filter(
                source__slug=catalogue.EDITORIAL_SOURCE_SLUG,
                content_kind="book",
                is_published=True,
            ).values_list("record", flat=True)
        )
        expected = [
            record["slug"]
            for record in sorted(
                stored,
                key=lambda record: (str(record.get("published", "")), str(record.get("slug", ""))),
                reverse=True,
            )
        ]

        self.assertEqual([book["slug"] for book in catalogue.books()], expected)
        self.assertTrue(expected)

    def test_a_book_resolves_by_slug_and_an_unknown_slug_is_simply_absent(self) -> None:
        first = catalogue.books()[0]
        resolved = catalogue.book(first["slug"])
        self.assertIsNotNone(resolved)
        assert resolved is not None
        self.assertEqual(resolved["slug"], first["slug"])
        self.assertEqual(resolved["public_path"], first["public_path"])
        self.assertEqual(resolved["answered_count"], first["answered_count"])
        self.assertIn("archive", resolved)
        self.assertIsNone(catalogue.book("no-such-book"))

    def test_the_homepage_counts_are_the_collections_the_catalogue_serves(self) -> None:
        counts = catalogue.collection_counts()

        self.assertEqual(
            counts,
            {
                "articles": len(catalogue.articles()),
                "podcasts": len(catalogue.podcasts()),
                "books": len(catalogue.books()),
                "people": len(catalogue.people()),
                "wiki": len(wiki_reader.wiki_pages()),
                "courses": len(catalogue.courses()),
                "media": len(catalogue.media()),
                "transcripts": sum(
                    1 for record in catalogue.podcasts() if record.get("has_transcript")
                ),
            },
        )
        # A loaded database actually publishes: the totals are not a shape
        # check against hardcoded zeros.
        self.assertTrue(counts["articles"])
        self.assertTrue(counts["wiki"])

    def test_a_collection_is_read_once_and_then_served_from_the_release_cache(self) -> None:
        catalogue.books()
        with CaptureQueriesContext(connection) as repeated:
            catalogue.books()

        # The stamps and the records are both held: the short-TTL stamp guard
        # (8208964f) keeps the stamp for five seconds, and the release cache
        # holds the rows, so a repeated read within the TTL issues no queries.
        # The records themselves were already held before that change (two
        # stamp lookups); the TTL only removes those two.
        self.assertEqual(len(repeated), 0)

    def test_person_paths_select_route_columns_and_cache_by_source_stamp(self) -> None:
        people = SyncedDocument.objects.filter(
            source__slug=catalogue.PEOPLE_SOURCE_SLUG,
            content_kind=catalogue.PEOPLE_KIND,
            is_published=True,
        ).exclude(slug="")
        profile = people.first()
        assert profile is not None
        new_path = "/people/catalogue-path-cache-test.html"
        profile.public_path = new_path
        profile.save(update_fields=["public_path", "updated_at"])
        catalogue._PERSON_PATHS_CACHE.clear()
        catalogue._person_paths_by_slug.cache_clear()
        self.addCleanup(catalogue._person_paths_by_slug.cache_clear)

        catalogue.synced_stamp(catalogue.PEOPLE_SOURCE_SLUG)
        with CaptureQueriesContext(connection) as cold:
            paths = catalogue.person_paths_by_slug()
        self.assertEqual(paths[profile.slug], new_path)
        self.assertEqual(len(cold), 1)
        projection = cold[0]["sql"].split(" FROM ", 1)[0]
        self.assertEqual(
            projection,
            'SELECT "content_synceddocument"."slug" AS "slug", '
            '"content_synceddocument"."public_path" AS "public_path"',
        )

        with self.assertNumQueries(0):
            self.assertIs(catalogue.person_paths_by_slug(), paths)
        catalogue._person_paths_by_slug.cache_clear()
        with self.assertNumQueries(0):
            self.assertEqual(catalogue.person_paths_by_slug(), paths)

        profile.is_published = False
        profile.save(update_fields=["is_published", "updated_at"])
        self.assertNotIn(profile.slug, catalogue.person_paths_by_slug())


class EmptyCatalogueTests(TestCase):
    """An un-ingested database publishes nothing, and that is a normal state."""

    def setUp(self) -> None:
        ContentSource.objects.filter(stable_id=catalogue.PUBLIC_CONTENT_STABLE_ID).update(
            enabled=False
        )
        # Every synced authority publishes editorial collections: an
        # un-ingested database has none of them.
        EngineContentSource.objects.filter(
            slug__in=(
                catalogue.EDITORIAL_SOURCE_SLUG,
                catalogue.PEOPLE_SOURCE_SLUG,
                catalogue.WIKI_SOURCE_SLUG,
                *catalogue.COURSE_SOURCE_SLUGS,
            )
        ).update(is_enabled=False)
        # ``update()`` sends no signals, so drop the TTL/stamp caches explicitly;
        # otherwise this read (and the next test) would see the enabled corpus.
        from test_support.cache_clearing import clear_all_read_caches

        clear_all_read_caches()

    def test_every_collection_is_empty_rather_than_a_failure(self) -> None:
        for name in catalogue.COLLECTION_NAMES:
            with self.subTest(collection=name):
                self.assertEqual(catalogue.records(catalogue.COLLECTION_KINDS[name]), ())

    def test_the_book_archive_and_its_detail_routes_render_and_miss(self) -> None:
        self.assertEqual(catalogue.books(), ())
        self.assertIsNone(catalogue.book("anything"))
        self.assertContains(self.client.get("/books"), "No books are available yet.")
        self.assertEqual(self.client.get("/books/anything.html").status_code, 404)

    def test_the_records_a_page_reads_are_absent_rather_than_invented(self) -> None:
        self.assertEqual(catalogue.articles(), ())
        # The profile bodies carry a marker canary that only counts what is
        # published; with nothing published there is nothing to count.
        self.assertEqual(catalogue.people(), ())
        self.assertEqual(catalogue.people_by_slug(), {})
        self.assertEqual(wiki_reader.wiki_pages(), ())
        self.assertIsNone(catalogue.media_at("/images/anything.png"))

    def test_the_singleton_records_read_as_the_absence_they_are(self) -> None:
        self.assertEqual(catalogue.wiki_graph(), {})
        self.assertEqual(catalogue.wiki_search(), {})
        self.assertEqual(catalogue.podcast_platforms(), ())
        self.assertEqual(catalogue.wiki_asset_paths(), frozenset())
        self.assertEqual(catalogue.collection_counts(), {key: 0 for key in catalogue.COUNT_KEYS})

    def test_every_hub_renders_and_every_detail_route_misses(self) -> None:
        # /podcast is the one hub that still refuses an empty catalogue rather
        # than rendering it: the show is listed by season, and a season list
        # with no seasons in it is a refusal the podcast pages have always made.
        for path in ("/", "/blog", "/books", "/wiki", "/events"):
            with self.subTest(path=path):
                self.assertEqual(self.client.get(path).status_code, 200)
        for path in ("/blog/anything.html", "/people/anyone.html", "/wiki/anything"):
            with self.subTest(path=path):
                self.assertEqual(self.client.get(path).status_code, 404)
