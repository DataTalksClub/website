from __future__ import annotations

import re
from datetime import datetime
from html import escape
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urlsplit

from django.conf import settings
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import Resolver404, resolve

from content import catalogue, wiki_reader
from content import projection_helpers as projection_builder
from content.event_content import event_groups
from courses.models.cohort import Cohort
from events.queries import published_event_records
from test_support.content_state import requires_media_bytes

from .pagination_support import catalogue_body


def _book(slug: str) -> dict[str, Any]:
    """The published book a test names, which the catalogue must hold."""

    record = catalogue.book(slug)
    assert record is not None, slug
    return record


class LinkParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.destinations: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = dict(attrs)
        attribute = "action" if tag == "form" else "href" if tag in {"a", "link"} else "src"
        if tag in {"a", "form", "link", "img", "script"} and values.get(attribute):
            self.destinations.append(values[attribute] or "")


class PublishedCatalogueTests(TestCase):
    #: Every published collection, named by the query it is read from.
    collections = {
        "articles": catalogue.articles,
        "podcasts": catalogue.podcasts,
        "books": catalogue.books,
        "people": catalogue.people,
        "wiki": wiki_reader.wiki_pages,
        "courses": catalogue.courses,
        "media": catalogue.media,
    }

    def test_accepted_provenance(self) -> None:
        for collection in (
            "articles",
            "podcasts",
            "books",
            "people",
            "wiki",
            "courses",
            "media",
        ):
            for record in self.collections[collection]():
                self.assertRegex(record["provenance"]["checksum"], r"^[0-9a-f]{64}$")
                self.assertTrue(record["provenance"]["source_path"])
                self.assertTrue(record["provenance"]["source_key"])
        # Events carry their provenance on the identity row rather than in the
        # catalogue, so they are checked from the records the pages read.
        for record in published_event_records():
            with self.subTest(event=record["slug"]):
                self.assertTrue(record["provenance"]["repository"])
                self.assertTrue(record["provenance"]["source_key"])

    def test_editorial_provenance_keeps_owner_approved_internal_sources(self) -> None:
        # Every record synced from one source shares that source's commit, so
        # any one record's revision names it -- there is no separate manifest
        # to read it from now that content arrives through the live sync
        # engine rather than a staged, reviewed release.
        preferred_revision = self.collections["articles"]()[0]["provenance"]["revision"]
        legacy_revision = catalogue.people()[0]["provenance"]["revision"]
        for collection, prefix in (
            ("articles", "articles/"),
            ("podcasts", "podcasts/"),
            ("books", "books/"),
        ):
            for record in self.collections[collection]():
                with self.subTest(slug=record["slug"]):
                    self.assertEqual(record["provenance"]["repository"], "DataTalksClub/content")
                    self.assertEqual(record["provenance"]["revision"], preferred_revision)
                    self.assertTrue(record["provenance"]["source_path"].startswith(prefix))
        for summary in catalogue.podcasts():
            if summary.get("has_transcript"):
                podcast = catalogue.podcast(summary["slug"])
                self.assertIsNotNone(podcast)
                assert podcast is not None
                self.assertEqual(
                    podcast["transcript_provenance"]["repository"],
                    "DataTalksClub/content",
                )
                self.assertEqual(
                    podcast["transcript_provenance"]["revision"],
                    preferred_revision,
                )
        for person in catalogue.people():
            self.assertEqual(
                person["provenance"]["repository"],
                "DataTalksClub/datatalksclub.github.io",
            )
            self.assertEqual(person["provenance"]["revision"], legacy_revision)
            self.assertTrue(person["provenance"]["source_path"].startswith("_people/"))
        for event in published_event_records():
            self.assertEqual(
                event["provenance"]["repository"],
                "DataTalksClub/datatalksclub.github.io",
            )
            self.assertEqual(event["provenance"]["revision"], legacy_revision)
            self.assertEqual(event["provenance"]["source_path"], "_data/events.yaml")

    def test_hubs_render_every_checked_record(self) -> None:
        """Every record is still reachable, now across the pages of a hub that pages.

        The books archive and the Wiki catalogue are paged (issues #174, #175), so a
        hub is read the way a visitor reads it: page one, then whatever page one links
        to.  Nothing may fall out of the catalogue between the pages.
        """

        for path, collection in (
            ("/blog", "articles"),
            ("/books", "books"),
            ("/wiki", "wiki"),
        ):
            with self.subTest(path=path):
                body = catalogue_body(self.client, path)
                for record in self.collections[collection]():
                    self.assertIn(f'href="{record["public_path"]}"', body)

        events = self.client.get("/events").content.decode()
        archive = catalogue_body(self.client, "/events/past")
        for event in published_event_records():
            self.assertIn(f'href="{event["public_path"]}"', events + archive)

    def test_book_details_render_source_backed_questions_and_answers(self) -> None:
        book = _book("synthetic-book-two")
        first_thread = book["archive"][0]
        self.assertEqual(first_thread["name"], "Synthetic Asker")
        self.assertIn("timeseries", first_thread["text"])
        self.assertEqual(first_thread["replies"][0]["name"], "Synthetic Answerer")

        response = self.client.get(book["public_path"])
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Questions and answers")
        self.assertContains(response, "Synthetic Asker")
        self.assertContains(response, "timeseries")
        self.assertContains(response, "Synthetic Answerer")
        self.assertContains(response, "data-book-question")
        self.assertContains(response, "data-book-answer")
        self.assertContains(response, 'rel="noopener noreferrer"')
        self.assertNotContains(response, "<script>alert")

        current_book = _book("synthetic-book-one")
        self.assertEqual(current_book["archive"], [])
        current_response = self.client.get(current_book["public_path"])
        self.assertNotContains(current_response, "Questions and answers")

    def test_a_markdown_summary_renders_as_real_markup_not_literal_syntax(self) -> None:
        """A book summary is source Markdown, not plain text (issue: raw Markdown).

        The record's own summary carries a bold heading and a bullet list written
        in Markdown.  Before the fix the page printed the source characters
        literally; it must now print the emphasis and the list they describe.
        """

        book = _book("synthetic-book-two")
        self.assertIn("**Synthetic Bold Point**", book["summary"])
        self.assertIn("* Synthetic Monte Carlo List Item", book["summary"])

        response = self.client.get(book["public_path"])
        self.assertEqual(response.status_code, 200)
        body = response.content.decode()

        self.assertContains(response, "<strong>Synthetic Bold Point</strong>")
        self.assertContains(response, "<li>Synthetic Monte Carlo List Item</li>")
        self.assertNotIn("**Synthetic Bold Point**", body)
        self.assertNotIn("* Synthetic Monte Carlo List Item", body)

    def test_the_book_detail_page_drops_the_redundant_promotional_flyer(self) -> None:
        """The "Book of the Week" flyer image duplicated the page's own heading,

        byline and cover credit, so it was removed from the visible body (issue:
        redundant promotional image).  The author's own person-chip portrait is a
        different image and stays; the Open Graph/Twitter share metadata, which
        legitimately reuses the flyer image, must still carry it.
        """

        book = _book("synthetic-book-two")
        self.assertTrue(book["media_available"])
        self.assertTrue(book["image_path"])

        response = self.client.get(book["public_path"])
        self.assertEqual(response.status_code, 200)
        body = response.content.decode()

        self.assertNotIn(f'src="{book["image_path"]}"', body)
        # The page draws the book's cover now, but never the flyer as one.
        self.assertNotIn(f'class="book-cover" src="{book["image_path"]}"', body)
        self.assertNotIn(f'alt="Artwork for {book["title"]}"', body)
        self.assertIn(book["image_path"], body)
        self.assertContains(response, 'property="og:image"')
        self.assertContains(response, 'name="twitter:image"')

    def test_the_book_detail_page_shows_the_cover_beside_the_title(self) -> None:
        book = _book("synthetic-book-two")
        self.assertEqual(book["cover_path"], "/images/books/synthetic-book-two/cover.jpg")

        response = self.client.get(book["public_path"])

        # Readability splits attributes across lines; assert each survives
        # on the cover image rather than one same-line substring.
        body = response.content.decode()
        self.assertIn('class="book-cover"', body)
        self.assertIn(book["cover_path"].split("/")[-1], body)
        self.assertIn(f'alt="Cover of {book["title"]}"', body)
        self.assertRegex(body, r'<img[^>]*class="book-cover"[^>]*>')

    def test_every_selected_detail_is_safe_and_canonical(self) -> None:
        catalogue = [
            record
            for collection in ("articles", "podcasts", "books", "people", "wiki")
            for record in self.collections[collection]()
        ]
        for record in [*catalogue, *published_event_records()]:
            with self.subTest(slug=record["slug"]):
                response = self.client.get(record["public_path"])
                self.assertEqual(response.status_code, 200)
                body = response.content.decode()
                self.assertIn(escape(record["title"]), body)
                self.assertContains(
                    response,
                    f'<link rel="canonical" href="https://datatalks.club{record["public_path"]}">',
                )
                provenance = record["provenance"]
                blocked_values = {
                    provenance["repository"],
                    provenance["revision"],
                    provenance["checksum"],
                    # An event's provenance is the identity row's legacy tuple,
                    # which records no link back to the source.
                    *([provenance["source_url"]] if "source_url" in provenance else []),
                    "Checked source",
                    "View source on GitHub",
                    "This page is maintained on",
                }
                transcript_provenance = record.get("transcript_provenance")
                if transcript_provenance:
                    blocked_values.update(
                        {
                            transcript_provenance["repository"],
                            transcript_provenance["revision"],
                            transcript_provenance["checksum"],
                            transcript_provenance["source_url"],
                        }
                    )
                for value in blocked_values:
                    self.assertNotIn(value, body)
                self.assertEqual(self.client.head(record["public_path"]).status_code, 200)
                self.assertEqual(self.client.post(record["public_path"]).status_code, 405)

    def test_people_relationships_use_exact_book_ids_and_collapse_recording_lineage(self) -> None:
        people = catalogue.people_by_slug()
        book_paths = {book["public_path"]: book for book in catalogue.books()}
        expected_book_relationships = {
            (author, book["public_path"])
            for book in catalogue.books()
            for author in book["authors"]
            if author in people
        }
        actual_book_relationships = {
            (person["slug"], relationship["public_path"])
            for person in catalogue.people()
            for relationship in person["relationships"]
            if relationship["role"] == "author" and relationship["public_path"] in book_paths
        }
        self.assertEqual(actual_book_relationships, expected_book_relationships)

        lineage = projection_builder._podcast_event_lineage(
            list(catalogue.podcasts()),
            list(published_event_records()),
        )
        podcasts = {episode["slug"]: episode for episode in catalogue.podcasts()}
        events = {record["slug"]: record for record in published_event_records()}
        for event_slug, podcast_slug in lineage.items():
            # The lineage answers to a source key as well as a slug, so that the
            # identity-aware build path can look an event up either way. Only
            # the slug half addresses a published record here.
            event = events.get(event_slug)
            if event is None:
                continue
            podcast = podcasts[podcast_slug]
            shared_people = {speaker["key"] for speaker in event["speakers"]} & set(
                podcast["guests"]
            )
            for person_slug in shared_people:
                with self.subTest(event=event_slug, podcast=podcast_slug, person=person_slug):
                    relationships = people[person_slug]["relationships"]
                    self.assertIn(
                        {
                            "role": "guest",
                            "label": podcast["title"],
                            "public_path": podcast["public_path"],
                        },
                        relationships,
                    )
                    self.assertNotIn(
                        {
                            "role": "speaker",
                            "label": event["title"],
                            "public_path": event["public_path"],
                        },
                        relationships,
                    )

        # A hardcoded check against one specific real person's ("belawiertz")
        # real event/podcast credits used to sit here -- editorial fact,
        # not application behavior beyond what the generic lineage loop above
        # already exercises structurally against whatever events/podcasts are
        # actually loaded.

    def test_event_boundaries_are_timezone_aware(self) -> None:
        before = event_groups(datetime.fromisoformat("2026-08-30T12:00:00+02:00"))
        after = event_groups(datetime.fromisoformat("2026-09-01T12:00:00+02:00"))
        self.assertTrue(all(event["starts_at_value"].tzinfo for event in before.upcoming))
        self.assertEqual(
            before.upcoming[-1]["slug"],
            "ai-dev-tools-zoomcamp-2026-course-launch",
        )
        self.assertFalse(after.upcoming)

    def test_wiki_fragments_and_corpus_targets_resolve(self) -> None:
        for page in wiki_reader.wiki_pages():
            response = self.client.get(page["public_path"])
            body = response.content.decode()
            for fragment in page["fragment_ids"]:
                self.assertRegex(body, rf'id="{re.escape(fragment)}"')

        person_relations = [
            relation
            for page in wiki_reader.wiki_pages()
            for relation in page["relations"]
            if relation["type"] == "person"
        ]
        self.assertTrue(
            all(relation["href"].startswith("/people/") for relation in person_relations)
        )

    def test_wiki_machine_and_server_rendered_routes_use_only_wiki_mount(self) -> None:
        for path in (
            "/wiki/search?q=machine+learning",
            "/wiki/search?q=%3Cscript%3E",
            "/wiki/search.json?q=machine+learning",
            "/wiki/graph",
            "/wiki/special-pages",
            "/wiki/special-pages/guides",
            "/wiki/feed.xml",
            "/wiki/sitemap.xml",
            "/wiki/robots.txt",
            "/wiki/graph/graph.json",
            "/wiki/search-corpus.json",
            "/wiki/assets/og-default.png",
        ):
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 200)
                if not path.endswith((".png", ".json")):
                    self.assertNotIn("/podwiki/", response.content.decode())

        graph = self.client.get("/wiki/graph/graph.json").json()
        search = self.client.get("/wiki/search-corpus.json").json()
        for document in graph["nodes"] + search["docs"]:
            url = document.get("url", "")
            self.assertFalse(url.startswith("/podwiki/"))
            if url.startswith("/wiki/"):
                self.assertNotIn("/wiki/wiki/", url)

    def test_podwiki_family_redirects_permanently_to_wiki(self) -> None:
        cases = (
            ("/podwiki", "/wiki"),
            ("/podwiki/", "/wiki"),
            ("/podwiki/wiki/a-a-testing/", "/wiki/a-a-testing"),
        )
        for path, expected_target in cases:
            with self.subTest(path=path):
                response = self.client.get(path, follow=False)
                self.assertEqual(response.status_code, 301)
                self.assertEqual(response.headers["Location"], expected_target)
                self.assertEqual(self.client.get(expected_target, follow=False).status_code, 200)

    def test_a_media_path_outside_the_catalogue_is_not_served(self) -> None:
        self.assertEqual(self.client.get("/images/../../manage.py").status_code, 404)

    @requires_media_bytes
    def test_media_routes_are_local_and_checked(self) -> None:
        """Every recorded object is served, with the content type its record names.

        The records are database rows, but the bytes come from the configured
        media store, so this needs a checkout whose local store has been
        hydrated. Without one every request is a fail-closed 502 -- which is the
        store behaving correctly, not the route being wrong.
        """

        for record in catalogue.media():
            with self.subTest(path=record["public_path"]):
                response = self.client.get(record["public_path"])
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.headers["Content-Type"], record["content_type"])

    def test_public_page_requests_do_not_mutate_the_database(self) -> None:
        paths = [
            "/",
            "/events",
            "/blog",
            "/wiki",
            "/wiki/search?q=data",
            "/courses",
        ]
        with CaptureQueriesContext(connection) as captured:
            for path in paths:
                self.assertEqual(self.client.get(path).status_code, 200)
        mutations = [
            query["sql"]
            for query in captured
            if re.match(r"\s*(INSERT|UPDATE|DELETE)", query["sql"], re.I)
        ]
        self.assertEqual(mutations, [])

    def test_existing_cmp_course_row_preserves_its_detail_view(self) -> None:
        record = catalogue.courses()[0]
        Cohort.objects.create(
            title=record["title"],
            slug=record["slug"],
            description="Database-backed course marker",
            visible=True,
        )
        response = self.client.get(record["public_path"])
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Database-backed course marker")

    def test_existing_cmp_course_rows_preserve_their_list_view(self) -> None:
        Cohort.objects.create(
            title="Database-backed catalog marker",
            slug="database-backed-catalog-marker",
            visible=True,
        )
        response = self.client.get("/courses")
        self.assertEqual(response.status_code, 200)
        self.assertIn("active_courses", response.context)
        self.assertContains(response, "Database-backed catalog marker")

    def test_rendered_catalogue_links_never_use_the_removed_mount(self) -> None:
        paths = (
            "/",
            "/blog",
            "/podcast",
            "/books",
            "/events",
            "/courses",
            "/wiki",
            "/wiki/graph",
        )
        for path in paths:
            parser = LinkParser()
            parser.feed(self.client.get(path).content.decode())
            self.assertFalse(any("/podwiki/" in destination for destination in parser.destinations))
            for destination in parser.destinations:
                parsed = urlsplit(destination)
                if parsed.scheme or parsed.netloc:
                    self.assertIn(parsed.scheme, {"http", "https"})
                    continue
                if not parsed.path or parsed.path.startswith("/static/"):
                    continue
                # WhiteNoise serves the root icons (``/favicon.ico`` and the
                # rest of ``WHITENOISE_ROOT``) before URL routing; such a link
                # resolves only when the file is really there.
                if (settings.WHITENOISE_ROOT / parsed.path.lstrip("/")).is_file():
                    continue
                try:
                    resolve(parsed.path)
                except Resolver404 as exc:
                    self.fail(f"{path} links to unresolved local path {destination}: {exc}")

    @override_settings(NOINDEX=True)
    def test_development_sitemaps_keep_the_checked_structure_under_noindex(self) -> None:
        response = self.client.get("/sitemap.xml")
        self.assertEqual(response.status_code, 200)
        self.assertIn("<sitemapindex", response.content.decode())
        self.assertIn("https://datatalks.club/sitemaps/wiki.xml", response.content.decode())
        self.assertIn(
            "https://datatalks.club/wiki/a-a-testing",
            self.client.get("/wiki/sitemap.xml").content.decode(),
        )

    @override_settings(NOINDEX=False)
    def test_production_sitemap_contains_projected_wiki_paths(self) -> None:
        body = self.client.get("/sitemap.xml").content.decode()
        self.assertIn("https://datatalks.club/sitemaps/wiki.xml", body)
        self.assertNotIn("/podwiki/", body)
        wiki_body = self.client.get("/wiki/sitemap.xml").content.decode()
        self.assertIn("https://datatalks.club/wiki/a-a-testing", wiki_body)
