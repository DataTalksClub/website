from __future__ import annotations

import hashlib
import io
import os
import subprocess
import tarfile
import tempfile
import unittest
from collections.abc import Sequence
from pathlib import Path
from unittest import mock

from community_base.content_sync.checkout import ImmutableCheckout
from community_base.content_sync.github import GitHubClient
from community_base.content_sync.media import media_store
from community_base.content_sync.models import ContentSource, SyncLog, SyncStatus
from community_base.content_sync.orchestration import sync_content_source
from community_base.content_sync.parsers import get_parser
from community_base.knowledge_base.models import (
    BODY_HTML_SITE,
    SECTION_DOCS,
    SECTION_WIKI,
    STATUS_PUBLISHED,
    KnowledgeBasePage,
)
from django.conf import settings as settings_module
from django.test import SimpleTestCase, TestCase
from PIL import Image

from content.faq_data import faq_course_path
from content.media_store import (
    LocalMediaStore,
    MediaStoreUnavailable,
    MemoryMediaStore,
    S3MediaStore,
    read_media_object,
)
from content.media_store import media_store as public_media_store
from content.models import SyncedDocument
from content.projection_helpers import ProjectionBuildError
from content.sync_parsers.base import ContentParserError, upsert_document
from content.sync_parsers.course import COURSE_SOURCE_SLUGS


def _person_markdown() -> str:
    return (
        "---\n"
        "short: alexeygrigorev\n"
        'title: "Alexey Grigorev"\n'
        'picture: "images/authors/alexeygrigorev.jpg"\n'
        'bio_short: "Author of ML bookcamp."\n'
        "linkedin: alexeygrigorev\n"
        "---\n"
        "\n"
        "Author of ML bookcamp.\n"
    )


def _article_markdown() -> str:
    return (
        "---\n"
        "title: Hello World\n"
        "authors:\n"
        "- alexeygrigorev\n"
        "description: A first post.\n"
        "datepublished: '2024-03-07'\n"
        "image: images/posts/hello-world/cover.png\n"
        "---\n"
        "\n"
        "A first paragraph.\n"
        "\n"
        "## Section One\n"
        "\n"
        "A second paragraph.\n"
    )


def _episode_yaml() -> bytes:
    return (
        b"slug: test-episode\n"
        b"legacy_path: /podcast/test-episode.html\n"
        b"title: A test episode\n"
        b"short: Test episode\n"
        b"description: A safe description.\n"
        b"season: 3\n"
        b"episode: 11\n"
        b"dateadded: '2024-05-01'\n"
        b"guests:\n"
        b"- fixture-guest\n"
        b"image: images/podcast/test-episode.jpg\n"
        b"ids:\n"
        b"  youtube: abc12345678\n"
        b"links:\n"
        b"  youtube: https://www.youtube.com/watch?v=abc12345678\n"
        b"transcript: e11-transcript.yaml\n"
        b"resources:\n"
        b"- title: Example\n"
        b"  url: https://example.com/resource\n"
    )


def _transcript_yaml() -> bytes:
    return (
        b"podcast: test-episode\n"
        b"segments:\n"
        b"- who: Alexey\n"
        b"  line: Hello and welcome.\n"
        b"  sec: 0\n"
        b"  time: '00:00:00'\n"
    )


def _book_yaml() -> bytes:
    return (
        b"slug: 20201214-ml-bookcamp\n"
        b"legacy_path: /books/20201214-ml-bookcamp.html\n"
        b"title: Machine Learning Bookcamp\n"
        b"description: A deterministic book description.\n"
        b"summary: The summary prose.\n"
        b"start: 2020-12-14\n"
        b"authors:\n"
        b"- fixture-book-author\n"
        b"cover: images/books/20201214-ml-bookcamp/cover.jpg\n"
        b"links:\n"
        b"- text: Book page\n"
        b"  link: https://example.com/book\n"
        b"archive:\n"
        b"- name: Reader\n"
        b"  text: What makes this book useful?\n"
        b"  replies:\n"
        b"  - name: Author\n"
        b"    text: It teaches with projects.\n"
    )


def _write_tree(tree: dict[str, bytes]) -> Path:
    root = Path(tempfile.mkdtemp(prefix="sync-parsers-test-"))
    for relative, payload in tree.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(payload)
    return root


def _jpeg(comment: bytes) -> bytes:
    # Signature-valid JPEG bytes; the parser checks signatures, not decodability.
    return b"\xff\xd8\xff" + comment + b"\xff\xd9"


def _png(comment: bytes) -> bytes:
    return b"\x89PNG\r\n\x1a\n" + comment


def _svg(body: str = "<svg xmlns='http://www.w3.org/2000/svg'></svg>") -> bytes:
    return body.encode()


class _CheckoutCase(TestCase):
    def checkout(self, tree: dict[str, bytes], commit: str = "a" * 40) -> ImmutableCheckout:
        return ImmutableCheckout(_write_tree(tree), commit_sha=commit)


def _source(slug: str) -> ContentSource:
    # The reference data seeds the podwiki source for the catalogue's synced
    # reads, so a parser test for that slug reuses the row instead of colliding.
    return ContentSource.objects.get_or_create(
        slug=slug,
        defaults={
            "repo_name": f"DataTalksClub/{slug}",
            "webhook_secret": "test-secret",
            "max_files": 100,
        },
    )[0]


class PeopleParserTests(_CheckoutCase):
    def setUp(self) -> None:
        super().setUp()
        # The reference data seeds the synced people rows the catalogue reads;
        # the parser contract tests exercise their own synced state from empty.
        SyncedDocument.objects.filter(source__slug="dtc-content").delete()

    def test_discover_upsert_update_and_delete(self) -> None:
        source = _source("dtc-content")
        parser = get_parser("people")
        tree = {
            "people/_template.md": b"template\n",
            "people/alexeygrigorev.md": _person_markdown().encode(),
            "images/authors/alexeygrigorev.jpg": _jpeg(b"portrait"),
        }
        with self.checkout(tree) as checkout:
            items = parser.discover(checkout, source)
            self.assertEqual(
                [item.key for item in items],
                ["alexeygrigorev", "images/authors/alexeygrigorev.jpg"],
            )
            record = items[0].data["record"]
            self.assertEqual(record["public_path"], "/people/alexeygrigorev.html")
            self.assertEqual(
                record["provenance"]["revision"],
                "a" * 40,
            )
            for item in items:
                parser.upsert(item, source, media_store())
        stored = SyncedDocument.objects.get(source=source, content_kind="people")
        self.assertEqual(stored.slug, "alexeygrigorev")
        self.assertEqual(stored.checksum, items[0].data["checksum"])
        self.assertTrue(stored.is_published)
        picture = SyncedDocument.objects.get(source=source, content_kind="media")
        self.assertEqual(picture.slug, "images/authors/alexeygrigorev.jpg")
        self.assertEqual(picture.public_path, "/images/authors/alexeygrigorev.jpg")
        self.assertEqual(
            picture.record["content_type"],
            "image/jpeg",
        )
        self.assertEqual(
            picture.record["provenance"]["repository"],
            "DataTalksClub/content",
        )

        with self.checkout(tree) as checkout:
            for item in parser.discover(checkout, source):
                result = parser.upsert(item, source, media_store())
        self.assertEqual(result.action, "unchanged")

        changed = dict(tree)
        changed["images/authors/alexeygrigorev.jpg"] = _jpeg(b"other portrait")
        with self.checkout(changed, commit="b" * 40) as checkout:
            for item in parser.discover(checkout, source):
                result = parser.upsert(item, source, media_store())
        # The picture row follows its bytes even though the profile did not move.
        self.assertEqual(result.action, "updated")

        self.assertEqual(parser.soft_delete_missing(set(), source), 2)
        self.assertFalse(SyncedDocument.objects.filter(source=source).exists())

    def test_refuses_a_picture_two_profiles_share(self) -> None:
        source = _source("dtc-content")
        parser = get_parser("people")
        second = (
            _person_markdown()
            .replace("alexeygrigorev", "fixturecolleague")
            .replace("images/authors/fixturecolleague.jpg", "images/authors/alexeygrigorev.jpg")
        )
        tree = {
            "people/alexeygrigorev.md": _person_markdown().encode(),
            "people/fixturecolleague.md": second.encode(),
            "images/authors/alexeygrigorev.jpg": _jpeg(b"portrait"),
        }
        with self.checkout(tree) as checkout:
            with self.assertRaises(ContentParserError):
                parser.discover(checkout, source)

    def test_ignores_other_sources(self) -> None:
        other = _source("some-other-site")
        parser = get_parser("people")
        with self.checkout({"people/alexeygrigorev.md": _person_markdown().encode()}) as checkout:
            self.assertEqual(parser.discover(checkout, other), [])
            self.assertEqual(parser.soft_delete_missing(set(), other), 0)

    def test_rejects_non_public_fields(self) -> None:
        source = _source("dtc-content")
        parser = get_parser("people")
        marked_up = _person_markdown().replace("linkedin: alexeygrigorev\n", "notes: private\n")
        with self.checkout({"people/alexeygrigorev.md": marked_up.encode()}) as checkout:
            with self.assertRaises(ContentParserError):
                parser.discover(checkout, source)


class ArticlesParserTests(_CheckoutCase):
    def setUp(self) -> None:
        super().setUp()
        # The reference data seeds the synced article rows the catalogue reads;
        # the parser contract tests exercise their own synced state from empty.
        SyncedDocument.objects.filter(source__slug="dtc-content").delete()

    def test_discover_upsert_and_delete(self) -> None:
        source = _source("dtc-content")
        parser = get_parser("article")
        tree = {
            "articles/2024-03-07-hello-world.md": _article_markdown().encode(),
            "images/posts/hello-world/cover.png": b"png-bytes",
        }
        with self.checkout(tree) as checkout:
            items = parser.discover(checkout, source)
            self.assertEqual([item.key for item in items], ["hello-world"])
            record = items[0].data["record"]
            self.assertEqual(record["public_path"], "/blog/hello-world.html")
            self.assertEqual(record["published"], "2024-03-07")
            self.assertEqual(record["authors"], ["alexeygrigorev"])
            self.assertIsNone(record["faq"])
            self.assertTrue(
                any(
                    block["kind"] == "heading" and block["text"] == "Section One"
                    for block in record["blocks"]
                )
            )
            result = parser.upsert(items[0], source, media_store())
        self.assertEqual(result.action, "created")
        stored = SyncedDocument.objects.get(source=source, content_kind="article")
        self.assertEqual(stored.title, "Hello World")
        self.assertEqual(parser.soft_delete_missing(set(), source), 1)
        self.assertFalse(SyncedDocument.objects.filter(source=source).exists())

    def test_an_embedded_image_replaced_in_place_updates_the_article(self) -> None:
        # The article file is unchanged; the image it embeds is redrawn at a new
        # size, and the stored block carries that size.
        source = _source("dtc-content")
        parser = get_parser("article")
        article = (
            _article_markdown()
            + '\n<img src="/images/posts/hello-world/chart.png" alt="A chart">\n'
        )

        def png(width: int, height: int) -> bytes:
            return (
                b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"
                + width.to_bytes(4, "big")
                + height.to_bytes(4, "big")
            )

        def sync(chart: bytes, commit: str) -> tuple[str, dict]:
            tree = {
                "articles/2024-03-07-hello-world.md": article.encode(),
                "images/posts/hello-world/cover.png": b"png-bytes",
                "images/posts/hello-world/chart.png": chart,
            }
            with self.checkout(tree, commit=commit) as checkout:
                (item,) = parser.discover(checkout, source)
                action = parser.upsert(item, source, media_store()).action
            (image,) = [
                block
                for block in SyncedDocument.objects.get(
                    source=source, stable_key="hello-world"
                ).record["blocks"]
                if block["kind"] == "image"
            ]
            return action, image

        self.assertEqual(sync(png(640, 480), "a" * 40)[0], "created")
        self.assertEqual(sync(png(640, 480), "b" * 40)[0], "unchanged")
        action, image = sync(png(1280, 720), "c" * 40)
        self.assertEqual(action, "updated")
        self.assertEqual((image["width"], image["height"]), (1280, 720))

    def test_frontmatter_faq_is_validated_into_pairs(self) -> None:
        source = _source("dtc-content")
        parser = get_parser("article")
        marked_up = _article_markdown().replace(
            "---\n",
            "---\nfaq:\n- question: What is this?\n  answer: 'A test.'\n",
            1,
        )
        with self.checkout({"articles/2024-03-07-hello-world.md": marked_up.encode()}) as checkout:
            (item,) = parser.discover(checkout, source)
        self.assertEqual(
            item.data["record"]["faq"],
            [{"id": "faq-what-is-this", "question": "What is this?", "answer": "A test."}],
        )

    def _discover_one(self, markdown: str) -> dict:
        parser = get_parser("article")
        tree = {"articles/2024-03-07-hello-world.md": markdown.encode()}
        with self.checkout(tree) as checkout:
            (item,) = parser.discover(checkout, _source("dtc-content"))
        return item.data["record"]

    def test_faq_include_becomes_a_typed_block_where_the_body_placed_it(self) -> None:
        # The legacy accordion include sat under the body's own FAQ heading and
        # before a closing note; the FAQ must render at that position.
        markdown = (
            _article_markdown().replace(
                "---\n", "---\nfaq:\n- question: What is this?\n  answer: 'A test.'\n", 1
            )
            + "\n## FAQs\n\n"
            "{% include faq-accordion.html faqs=site.data.faqs.hello-world %}\n"
            "\n<em>A closing note.</em>\n"
        )
        blocks = self._discover_one(markdown)["blocks"]
        kinds = [block["kind"] for block in blocks]
        self.assertEqual(kinds.count("faq"), 1)
        position = kinds.index("faq")
        self.assertEqual(blocks[position], {"kind": "faq"})
        self.assertEqual(blocks[position - 1]["kind"], "heading")
        self.assertEqual(blocks[position - 1]["text"], "FAQs")
        self.assertIn("A closing note.", blocks[position + 1]["text"])
        self.assertFalse(any("include" in str(block.get("text", "")) for block in blocks))

    def test_frontmatter_faq_without_a_marker_has_no_faq_block(self) -> None:
        markdown = _article_markdown().replace(
            "---\n", "---\nfaq:\n- question: What is this?\n  answer: 'A test.'\n", 1
        )
        record = self._discover_one(markdown)
        self.assertNotIn("faq", [block["kind"] for block in record["blocks"]])
        self.assertEqual(len(record["faq"]), 1)

    def test_faq_marker_without_frontmatter_faq_is_refused(self) -> None:
        markdown = _article_markdown() + "\n{% include faq-accordion.html faqs=x %}\n"
        with self.assertRaises(ContentParserError):
            self._discover_one(markdown)

    def test_repeated_faq_marker_is_refused(self) -> None:
        marker = "\n{% include faq-accordion.html faqs=x %}\n"
        markdown = (
            _article_markdown().replace(
                "---\n", "---\nfaq:\n- question: What is this?\n  answer: 'A test.'\n", 1
            )
            + marker
            + marker
        )
        with self.assertRaisesRegex(ProjectionBuildError, "FAQ marker repeated"):
            self._discover_one(markdown)

    def test_frontmatter_sponsor_is_validated(self) -> None:
        markdown = _article_markdown().replace(
            "---\n", "---\nsponsor:\n  name: Arize\n  url: https://arize.com/\n", 1
        )
        self.assertEqual(
            self._discover_one(markdown)["sponsor"], {"name": "Arize", "url": "https://arize.com/"}
        )
        self.assertIsNone(self._discover_one(_article_markdown())["sponsor"])

    def test_frontmatter_show_on_home_defaults_to_shown_and_false_hides(self) -> None:
        self.assertIs(self._discover_one(_article_markdown())["show_on_home"], True)
        hidden = _article_markdown().replace("---\n", "---\nshow_on_home: false\n", 1)
        self.assertIs(self._discover_one(hidden)["show_on_home"], False)
        shown = _article_markdown().replace("---\n", "---\nshow_on_home: true\n", 1)
        self.assertIs(self._discover_one(shown)["show_on_home"], True)
        wrong = _article_markdown().replace("---\n", "---\nshow_on_home: nope\n", 1)
        with self.assertRaises(ContentParserError):
            self._discover_one(wrong)

    def test_frontmatter_preview_names_the_thumbnail_and_derives_the_social_card(self) -> None:
        parser = get_parser("article")
        markdown = _article_markdown().replace(
            "---\n", "---\npreview: images/posts/hello-world/preview.png\n", 1
        )
        tree = {
            "articles/2024-03-07-hello-world.md": markdown.encode(),
            "images/posts/hello-world/preview.png": _png(b"square"),
            "images/posts/hello-world/preview-og.png": _png(b"social"),
        }
        with self.checkout(tree) as checkout:
            (item,) = parser.discover(checkout, _source("dtc-content"))
        record = item.data["record"]
        self.assertEqual(record["preview_source"], "images/posts/hello-world/preview.png")
        self.assertEqual(record["preview_og_source"], "images/posts/hello-world/preview-og.png")
        self.assertIsNone(self._discover_one(_article_markdown())["preview_source"])

    def test_preview_outside_posts_or_without_its_social_card_is_refused(self) -> None:
        parser = get_parser("article")
        for preview, files in (
            ("images/authors/x.png", ("images/authors/x.png", "images/authors/x-og.png")),
            ("images/posts/hello-world/../x.png", ()),
            ("images/posts/hello-world/preview.png", ("images/posts/hello-world/preview.png",)),
        ):
            markdown = _article_markdown().replace("---\n", f"---\npreview: {preview}\n", 1)
            tree = {"articles/2024-03-07-hello-world.md": markdown.encode()}
            tree.update({path: _png(b"x") for path in files})
            with (
                self.subTest(preview=preview),
                self.checkout(tree) as checkout,
                self.assertRaises(ContentParserError),
            ):
                parser.discover(checkout, _source("dtc-content"))

    def _discover_tree(self, markdown: str, files: dict[str, bytes]) -> dict:
        parser = get_parser("article")
        tree = {"articles/2024-03-07-hello-world.md": markdown.encode(), **files}
        with self.checkout(tree) as checkout:
            (item,) = parser.discover(checkout, _source("dtc-content"))
        return item.data["record"]

    def test_the_first_body_image_is_the_articles_picture(self) -> None:
        markdown = (
            _article_markdown()
            + "\n![a remote one](https://example.test/remote.png)\n"
            + "\n![first](/images/posts/hello-world/first.png)\n"
            + "\n![second](/images/posts/hello-world/second.png)\n"
        )
        record = self._discover_tree(
            markdown,
            {
                "images/posts/hello-world/first.png": _png(b"first"),
                "images/posts/hello-world/second.png": _png(b"second"),
            },
        )
        # A remote image is never published, so it is never the picture.
        self.assertEqual(record["card_source"], "images/posts/hello-world/first.png")
        self.assertIsNone(record["preview_source"])
        self.assertIsNone(self._discover_one(_article_markdown())["card_source"])

    def test_frontmatter_cover_overrides_the_first_body_image(self) -> None:
        markdown = (
            _article_markdown().replace(
                "---\n", "---\ncover: images/posts/hello-world/cover-art.png\n", 1
            )
            + "\n![first](/images/posts/hello-world/first.png)\n"
        )
        record = self._discover_tree(
            markdown,
            {
                "images/posts/hello-world/first.png": _png(b"first"),
                "images/posts/hello-world/cover-art.png": _png(b"cover"),
            },
        )
        self.assertEqual(record["card_source"], "images/posts/hello-world/cover-art.png")

    def test_cover_outside_posts_or_missing_is_refused(self) -> None:
        parser = get_parser("article")
        for cover, files in (
            ("images/authors/x.png", ("images/authors/x.png",)),
            ("images/posts/hello-world/../x.png", ()),
            ("images/posts/hello-world/missing.png", ()),
            ("https://example.test/x.png", ()),
        ):
            markdown = _article_markdown().replace("---\n", f"---\ncover: {cover}\n", 1)
            tree = {"articles/2024-03-07-hello-world.md": markdown.encode()}
            tree.update({path: _png(b"x") for path in files})
            with (
                self.subTest(cover=cover),
                self.checkout(tree) as checkout,
                self.assertRaises(ContentParserError),
            ):
                parser.discover(checkout, _source("dtc-content"))

    def test_a_generated_preview_beside_an_image_is_refused(self) -> None:
        # The generated card stands in only where the article has no picture.
        parser = get_parser("article")
        markdown = (
            _article_markdown().replace(
                "---\n", "---\npreview: images/posts/hello-world/preview.png\n", 1
            )
            + "\n![first](/images/posts/hello-world/first.png)\n"
        )
        tree = {
            "articles/2024-03-07-hello-world.md": markdown.encode(),
            "images/posts/hello-world/first.png": _png(b"first"),
            "images/posts/hello-world/preview.png": _png(b"square"),
            "images/posts/hello-world/preview-og.png": _png(b"social"),
        }
        with self.checkout(tree) as checkout, self.assertRaises(ContentParserError):
            parser.discover(checkout, _source("dtc-content"))

    def test_malformed_sponsor_is_refused(self) -> None:
        for sponsor in (
            "sponsor: Arize\n",
            "sponsor:\n  name: Arize\n",
            "sponsor:\n  name: Arize\n  url: javascript:alert(1)\n",
            "sponsor:\n  name: Arize\n  url: http://arize.com/\n",
            "sponsor:\n  name: ''\n  url: https://arize.com/\n",
        ):
            with self.subTest(sponsor=sponsor), self.assertRaises(ContentParserError):
                self._discover_one(_article_markdown().replace("---\n", "---\n" + sponsor, 1))

    def test_ignores_other_sources_and_undated_names(self) -> None:
        other = _source("some-other-site")
        parser = get_parser("article")
        tree = {
            "articles/2024-03-07-hello-world.md": _article_markdown().encode(),
            "articles/notes.md": _article_markdown().encode(),
        }
        with self.checkout(tree) as checkout:
            self.assertEqual(parser.discover(checkout, other), [])
            with self.assertRaises(ContentParserError):
                parser.discover(checkout, _source("dtc-content"))


class MediaParserTests(_CheckoutCase):
    def setUp(self) -> None:
        super().setUp()
        # The reference data seeds the synced media rows the catalogue reads;
        # the parser contract tests exercise their own synced state from empty.
        SyncedDocument.objects.filter(source__slug="dtc-content").delete()

    def test_discover_upsert_and_delete(self) -> None:
        source = _source("dtc-content")
        parser = get_parser("media")
        tree = {
            "articles/2024-03-07-hello-world.md": _article_markdown().encode(),
            "images/posts/hello-world/cover.png": _png(b"post cover"),
            "images/podcast/badges/spotify.svg": _svg(),
            "images/podcast/test-episode.jpg": _jpeg(b"episode art"),
            "images/books/20201214-ml-bookcamp/cover.jpg": _jpeg(b"book cover"),
            # Outside the reviewed prefixes: not media, however image-like.
            "images/authors/alexeygrigorev.jpg": _jpeg(b"portrait"),
            "images/posts-unrelated/cover.jpg": _jpeg(b"unrelated"),
        }
        with self.checkout(tree) as checkout:
            items = parser.discover(checkout, source)
            self.assertEqual(
                [item.key for item in items],
                [
                    "images/books/20201214-ml-bookcamp/cover.jpg",
                    "images/podcast/badges/spotify.svg",
                    "images/podcast/test-episode.jpg",
                    "images/posts/hello-world/cover.png",
                ],
            )
            for item in items:
                parser.upsert(item, source, media_store())
        stored = {
            document.slug: document
            for document in SyncedDocument.objects.filter(source=source, content_kind="media")
        }
        self.assertEqual(len(stored), 4)
        svg = stored["images/podcast/badges/spotify.svg"]
        self.assertEqual(svg.record["content_type"], "image/svg+xml")
        self.assertEqual(svg.public_path, "/images/podcast/badges/spotify.svg")
        cover = stored["images/books/20201214-ml-bookcamp/cover.jpg"]
        self.assertEqual(cover.record["provenance"]["repository"], "DataTalksClub/content")
        self.assertEqual(cover.record["provenance"]["revision"], "a" * 40)
        self.assertEqual(cover.checksum, cover.record["provenance"]["checksum"])

        with self.checkout(tree) as checkout:
            for item in parser.discover(checkout, source):
                result = parser.upsert(item, source, media_store())
        self.assertEqual(result.action, "unchanged")

        changed = dict(tree)
        changed["images/posts/hello-world/cover.png"] = _png(b"repainted cover")
        with self.checkout(changed, commit="b" * 40) as checkout:
            for item in parser.discover(checkout, source):
                result = parser.upsert(item, source, media_store())
        self.assertEqual(result.action, "updated")

        withdrawn = dict(tree)
        del withdrawn["images/podcast/test-episode.jpg"]
        with self.checkout(withdrawn, commit="c" * 40) as checkout:
            seen = {item.key for item in parser.discover(checkout, source)}
        self.assertEqual(parser.soft_delete_missing(seen, source), 1)
        self.assertFalse(
            SyncedDocument.objects.filter(
                source=source, stable_key="images/podcast/test-episode.jpg"
            ).exists()
        )

    def test_a_webp_article_image_publishes_with_its_size(self) -> None:
        source = _source("dtc-content")
        parser = get_parser("media")
        out = io.BytesIO()
        Image.new("RGB", (64, 40), (40, 120, 200)).save(out, "WEBP", quality=82)
        tree = {"images/posts/hello-world/cover.webp": out.getvalue()}
        with self.checkout(tree) as checkout:
            (item,) = parser.discover(checkout, source)
        record = item.data["record"]
        self.assertEqual(record["content_type"], "image/webp")
        self.assertEqual((record["width"], record["height"]), (64, 40))

    def test_rejects_files_the_reviewed_rules_refuse(self) -> None:
        source = _source("dtc-content")
        parser = get_parser("media")
        for relative, payload in (
            ("images/posts/hello-world/cover.txt", b"not an image"),
            ("images/posts/hello-world/cover.png", b"truncated"),
            ("images/posts/hello-world/cover.jpg", b"\xff\xd8\xff" + b"no terminator"),
            ("images/posts/hello-world/cover.svg", b"<script>alert(1)</script>"),
            ("images/posts/hello-world/cover.webp", b"RIFF\x00\x00\x00\x00WAVE"),
        ):
            with self.subTest(relative=relative):
                with self.checkout({relative: payload}) as checkout:
                    with self.assertRaises(ContentParserError):
                        parser.discover(checkout, source)

    def test_ignores_other_sources(self) -> None:
        other = _source("some-other-content")
        parser = get_parser("media")
        tree = {"images/posts/hello-world/cover.png": _png(b"post cover")}
        with self.checkout(tree) as checkout:
            self.assertEqual(parser.discover(checkout, other), [])
            self.assertEqual(parser.soft_delete_missing(set(), other), 0)


class PodcastsParserTests(_CheckoutCase):
    def setUp(self) -> None:
        super().setUp()
        # The reference data seeds the synced podcast rows the catalogue reads;
        # the parser contract tests exercise their own synced state from empty.
        SyncedDocument.objects.filter(source__slug="dtc-content").delete()

    def test_discover_upsert_update_and_delete(self) -> None:
        source = _source("dtc-content")
        parser = get_parser("podcast")
        tree = {
            "podcasts/s03/e11.yaml": _episode_yaml(),
            "podcasts/s03/e11-transcript.yaml": _transcript_yaml(),
            "podcasts/_s12e08.yaml": b"slug: draft\n",
            "images/podcast/test-episode.jpg": b"jpeg-bytes",
        }
        with self.checkout(tree) as checkout:
            items = parser.discover(checkout, source)
            self.assertEqual([item.key for item in items], ["test-episode"])
            record = items[0].data["record"]
            self.assertEqual(record["public_path"], "/podcast/s03/e11-test-episode")
            self.assertEqual(record["season"], 3)
            self.assertEqual(record["episode"], 11)
            self.assertEqual(record["guests"], ["fixture-guest"])
            self.assertEqual(
                record["links"], {"youtube": "https://www.youtube.com/watch?v=abc12345678"}
            )
            self.assertEqual(record["video"], {"provider": "youtube", "id": "abc12345678"})
            self.assertEqual([resource["title"] for resource in record["resources"]], ["Example"])
            self.assertEqual(len(record["transcript"]), 1)
            self.assertEqual(record["transcript"][0]["line"], "Hello and welcome.")
            self.assertEqual(
                record["transcript_provenance"]["source_path"],
                "podcasts/s03/e11-transcript.yaml",
            )
            self.assertEqual(record["provenance"]["revision"], "a" * 40)
            result = parser.upsert(items[0], source, media_store())
        self.assertEqual(result.action, "created")
        stored = SyncedDocument.objects.get(source=source, content_kind="podcast")
        self.assertEqual(stored.slug, "test-episode")

        with self.checkout(tree) as checkout:
            (item,) = parser.discover(checkout, source)
            result = parser.upsert(item, source, media_store())
        self.assertEqual(result.action, "unchanged")

        changed = dict(tree)
        changed["podcasts/s03/e11.yaml"] = _episode_yaml().replace(
            b"A safe description.", b"Updated description."
        )
        with self.checkout(changed, commit="b" * 40) as checkout:
            (item,) = parser.discover(checkout, source)
            result = parser.upsert(item, source, media_store())
        self.assertEqual(result.action, "updated")

        self.assertEqual(parser.soft_delete_missing(set(), source), 1)
        self.assertFalse(SyncedDocument.objects.filter(source=source).exists())

    def test_episode_summary_is_carried_into_the_record(self) -> None:
        source = _source("dtc-content")
        parser = get_parser("podcast")
        summarized = _episode_yaml() + (
            b"summary: |-\n  First paragraph of the summary.\n\n  Second paragraph.\n"
        )
        tree = {
            "podcasts/s03/e11.yaml": summarized,
            "podcasts/s03/e11-transcript.yaml": _transcript_yaml(),
            "images/podcast/test-episode.jpg": b"jpeg-bytes",
        }
        with self.checkout(tree) as checkout:
            (item,) = parser.discover(checkout, source)
        self.assertEqual(
            item.data["record"]["summary"],
            "First paragraph of the summary.\n\nSecond paragraph.",
        )

        plain = dict(tree, **{"podcasts/s03/e11.yaml": _episode_yaml()})
        with self.checkout(plain) as checkout:
            (item,) = parser.discover(checkout, source)
        self.assertEqual(item.data["record"]["summary"], "")

    def _sync_once(self, tree: dict[str, bytes], commit: str) -> str:
        source = _source("dtc-content")
        parser = get_parser("podcast")
        with self.checkout(tree, commit=commit) as checkout:
            (item,) = parser.discover(checkout, source)
            return parser.upsert(item, source, media_store()).action

    def _episode_tree(self, transcript: bytes) -> dict[str, bytes]:
        return {
            "podcasts/s03/e11.yaml": _episode_yaml(),
            "podcasts/s03/e11-transcript.yaml": transcript,
            "images/podcast/test-episode.jpg": b"jpeg-bytes",
        }

    def test_a_transcript_only_edit_updates_the_episode(self) -> None:
        # Issue #464: the episode file is byte-identical; only its transcript
        # gains a chapter header and an edited line.
        self.assertEqual(
            self._sync_once(self._episode_tree(_transcript_yaml()), "a" * 40), "created"
        )
        before = SyncedDocument.objects.get(source__slug="dtc-content", content_kind="podcast")

        edited = (
            b"podcast: test-episode\n"
            b"segments:\n"
            b"- header: Introduction\n"
            b"- who: Alexey\n"
            b"  line: Hello and welcome back.\n"
            b"  sec: 0\n"
            b"  time: '00:00:00'\n"
        )
        self.assertEqual(self._sync_once(self._episode_tree(edited), "b" * 40), "updated")

        stored = SyncedDocument.objects.get(pk=before.pk)
        self.assertNotEqual(stored.checksum, before.checksum)
        self.assertEqual(
            stored.record["transcript"],
            [
                {"header": "Introduction"},
                {"line": "Hello and welcome back.", "sec": 0, "time": "00:00:00", "who": "Alexey"},
            ],
        )
        self.assertEqual(
            stored.record["transcript_provenance"]["checksum"],
            hashlib.sha256(edited).hexdigest(),
        )
        self.assertEqual(stored.record["transcript_provenance"]["revision"], "b" * 40)
        # The episode file itself did not change, so its own provenance digest holds.
        self.assertEqual(
            stored.record["provenance"]["checksum"], before.record["provenance"]["checksum"]
        )

    def test_unchanged_episode_and_transcript_stay_unchanged_on_a_new_commit(self) -> None:
        tree = self._episode_tree(_transcript_yaml())
        self.assertEqual(self._sync_once(tree, "a" * 40), "created")
        before = SyncedDocument.objects.get(source__slug="dtc-content", content_kind="podcast")

        # A push that touches neither file must not rewrite the row, even though
        # the commit (and so every provenance revision) moved.
        self.assertEqual(self._sync_once(tree, "c" * 40), "unchanged")

        stored = SyncedDocument.objects.get(pk=before.pk)
        self.assertEqual(stored.checksum, before.checksum)
        self.assertEqual(stored.record, before.record)
        self.assertEqual(stored.record["provenance"]["revision"], "a" * 40)

    def test_a_linked_episodes_new_route_updates_the_linking_episode(self) -> None:
        # Resources resolve against the whole catalogue: a root-relative link to
        # another episode follows that episode's route, which this file does not hold.
        source = _source("dtc-content")
        parser = get_parser("podcast")
        linking = _episode_yaml().replace(
            b"  url: https://example.com/resource\n",
            b"  url: /podcast/other-episode.html\n",
        )
        other = (
            b"slug: other-episode\n"
            b"legacy_path: /podcast/other-episode.html\n"
            b"title: Another episode\n"
            b"season: 3\n"
            b"episode: 12\n"
            b"dateadded: 2024-05-01\n"
        )
        tree = {
            "podcasts/s03/e11.yaml": linking,
            "podcasts/s03/e12.yaml": other,
            "images/podcast/test-episode.jpg": b"jpeg-bytes",
        }
        tree["podcasts/s03/e11.yaml"] = tree["podcasts/s03/e11.yaml"].replace(
            b"transcript: e11-transcript.yaml\n", b""
        )

        def sync(current: dict[str, bytes], commit: str) -> dict[str, str]:
            with self.checkout(current, commit=commit) as checkout:
                items = parser.discover(checkout, source)
                return {
                    item.key: parser.upsert(item, source, media_store()).action for item in items
                }

        self.assertEqual(
            sync(tree, "a" * 40), {"other-episode": "created", "test-episode": "created"}
        )
        first = SyncedDocument.objects.get(source=source, stable_key="test-episode")
        self.assertEqual(first.record["resources"][0]["url"], "/podcast/s03/e12-other-episode")

        moved = dict(tree)
        moved["podcasts/s03/e12.yaml"] = other.replace(b"episode: 12", b"episode: 13")
        self.assertEqual(
            sync(moved, "b" * 40), {"other-episode": "updated", "test-episode": "updated"}
        )
        first.refresh_from_db()
        self.assertEqual(first.record["resources"][0]["url"], "/podcast/s03/e13-other-episode")

    def test_rejects_misnamed_transcripts(self) -> None:
        source = _source("dtc-content")
        parser = get_parser("podcast")
        marked_up = _episode_yaml().replace(
            b"transcript: e11-transcript.yaml", b"transcript: wrong-name.yaml"
        )
        tree = {
            "podcasts/s03/e11.yaml": marked_up,
            "podcasts/s03/wrong-name.yaml": _transcript_yaml(),
        }
        with self.checkout(tree) as checkout:
            with self.assertRaises(ContentParserError):
                parser.discover(checkout, source)

    def test_accepts_flat_layout_transcript_references(self) -> None:
        source = _source("dtc-content")
        parser = get_parser("podcast")
        marked_up = _episode_yaml().replace(
            b"transcript: e11-transcript.yaml", b"transcript: transcripts/test-episode.yaml"
        )
        tree = {
            "podcasts/test-episode.yaml": marked_up,
            "podcasts/transcripts/test-episode.yaml": _transcript_yaml(),
        }
        with self.checkout(tree) as checkout:
            (item,) = parser.discover(checkout, source)
        self.assertEqual(len(item.data["record"]["transcript"]), 1)
        self.assertEqual(
            item.data["record"]["transcript_provenance"]["source_path"],
            "podcasts/transcripts/test-episode.yaml",
        )

    def test_ignores_other_sources(self) -> None:
        other = _source("some-other-site")
        parser = get_parser("podcast")
        tree = {"podcasts/s03/e11.yaml": _episode_yaml()}
        with self.checkout(tree) as checkout:
            self.assertEqual(parser.discover(checkout, other), [])
            self.assertEqual(parser.soft_delete_missing(set(), other), 0)


class BooksParserTests(_CheckoutCase):
    def setUp(self) -> None:
        super().setUp()
        # The reference data seeds the synced book rows the catalogue reads;
        # the parser contract tests exercise their own synced state from empty.
        SyncedDocument.objects.filter(source__slug="dtc-content").delete()

    def test_discover_upsert_and_delete(self) -> None:
        source = _source("dtc-content")
        parser = get_parser("book")
        tree = {
            "books/2020/201214-ml-bookcamp.yaml": _book_yaml(),
            "books/_draft-book.yaml": b"slug: draft\n",
            "images/books/20201214-ml-bookcamp/cover.jpg": b"jpeg-bytes",
        }
        with self.checkout(tree) as checkout:
            items = parser.discover(checkout, source)
            self.assertEqual([item.key for item in items], ["20201214-ml-bookcamp"])
            record = items[0].data["record"]
            # The stable identity keeps the week's date; the public address drops it.
            self.assertEqual(record["slug"], "20201214-ml-bookcamp")
            self.assertEqual(record["public_path"], "/books/ml-bookcamp.html")
            self.assertEqual(record["authors"], ["fixture-book-author"])
            self.assertEqual(record["published"], "2020-12-14")
            self.assertEqual(
                record["links"], [{"label": "Book page", "url": "https://example.com/book"}]
            )
            self.assertEqual(record["image_source"], "images/books/20201214-ml-bookcamp/cover.jpg")
            self.assertEqual(record["cover_source"], "images/books/20201214-ml-bookcamp/cover.jpg")
            self.assertEqual(len(record["archive"]), 1)
            self.assertEqual(record["provenance"]["revision"], "a" * 40)
            result = parser.upsert(items[0], source, media_store())
        self.assertEqual(result.action, "created")
        stored = SyncedDocument.objects.get(source=source, content_kind="book")
        self.assertEqual(stored.title, "Machine Learning Bookcamp")
        self.assertEqual(stored.stable_key, "20201214-ml-bookcamp")
        self.assertEqual(stored.public_path, "/books/ml-bookcamp.html")
        self.assertEqual(parser.soft_delete_missing(set(), source), 1)
        self.assertFalse(SyncedDocument.objects.filter(source=source).exists())

    def test_ignores_other_sources(self) -> None:
        other = _source("some-other-site")
        parser = get_parser("book")
        tree = {"books/2020/201214-ml-bookcamp.yaml": _book_yaml()}
        with self.checkout(tree) as checkout:
            self.assertEqual(parser.discover(checkout, other), [])
            self.assertEqual(parser.soft_delete_missing(set(), other), 0)


def _docs_page(title: str, parent: str | None = None, body: str = "A paragraph.\n") -> bytes:
    frontmatter = f"title: {title}\nnav_order: 1\n"
    if parent is not None:
        frontmatter += f"parent: {parent}\n"
    return f"---\n{frontmatter}---\n\n{body}".encode()

    def test_two_books_whose_slugs_differ_only_in_the_date_refuse_the_run(self) -> None:
        source = _source("dtc-content")
        parser = get_parser("book")
        second = _book_yaml().replace(b"20201214-ml-bookcamp", b"20221214-ml-bookcamp")
        tree = {
            "books/2020/201214-ml-bookcamp.yaml": _book_yaml(),
            "books/2022/221214-ml-bookcamp.yaml": second,
        }
        with (
            self.checkout(tree) as checkout,
            self.assertRaisesRegex(ContentParserError, "book public path collision"),
        ):
            parser.discover(checkout, source)


class DocsParserTests(_CheckoutCase):
    def setUp(self) -> None:
        super().setUp()
        # The reference data seeds the documentation pages the read model
        # serves; the parser contract tests exercise their own state from empty.
        KnowledgeBasePage.objects.filter(section=SECTION_DOCS).delete()

    def test_discover_scopes_pages_and_resolves_hierarchy(self) -> None:
        source = _source("dtc-docs")
        other = _source("dtc-content")
        parser = get_parser("docs")
        tree = {
            "index.md": _docs_page("Docs Home"),
            "courses/faq-course/index.md": _docs_page("FAQ Course", parent="Docs Home"),
            "general/deep-dive.md": _docs_page(
                "Deep Dive",
                parent="FAQ Course",
                body="A paragraph.\n\n![Diagram](images/diagram.png)\n",
            ),
            "general/_partial.md": b"partial\n",
            "drafts/unfinished.md": _docs_page("Unfinished"),
            "README.md": _docs_page("Stray Readme"),
            "general/images/diagram.png": b"png-bytes",
        }
        with self.checkout(tree) as checkout:
            self.assertEqual(parser.discover(checkout, other), [])
            items = parser.discover(checkout, source)
            # A parent is stored before its children, so the items come back
            # parents first rather than in key order.
            self.assertEqual(
                [item.key for item in items],
                ["index", "courses/faq-course", "general/deep-dive"],
            )
            home, course, deep = items
            self.assertEqual(home.data["public_path"], "/docs/")
            self.assertEqual(course.data["public_path"], "/docs/courses/faq-course/")
            self.assertEqual(deep.data["public_path"], "/docs/general/deep-dive/")
            self.assertIsNone(home.data["parent_key"])
            self.assertEqual(course.data["record"]["parent"], "Docs Home")
            self.assertEqual(course.data["parent_key"], "index")
            self.assertEqual(deep.data["parent_key"], "courses/faq-course")
            self.assertEqual(deep.data["record"]["images"], ["general/images/diagram.png"])
            self.assertIn("<p>A paragraph.", deep.data["body_html"])

    def test_discover_disambiguates_duplicate_parent_titles_with_grand_parent_and_path(
        self,
    ) -> None:
        # Both courses/zoomcamp-logistics/slack.md and general/slack.md are
        # titled "Slack".  A child under general/slack/ declaring
        # ``parent: Slack`` and ``grand_parent: General`` must attach to
        # general/slack rather than courses/zoomcamp-logistics/slack, which
        # sorts earlier by key.
        source = _source("dtc-docs")
        parser = get_parser("docs")
        tree = {
            "index.md": _docs_page("Docs Home"),
            "courses/index.md": _docs_page("Courses"),
            "courses/zoomcamp-logistics/index.md": _docs_page(
                "Zoomcamp Logistics", parent="Courses"
            ),
            "courses/zoomcamp-logistics/communication.md": _docs_page(
                "Communication", parent="Zoomcamp Logistics"
            ),
            "courses/zoomcamp-logistics/slack.md": _docs_page("Slack", parent="Communication"),
            "general/index.md": _docs_page("General"),
            "general/slack.md": _docs_page("Slack", parent="General"),
            "general/slack/linkedin-verification.md": (
                b"---\n"
                b"title: LinkedIn Verification\n"
                b"parent: Slack\n"
                b"grand_parent: General\n"
                b"---\n\nBody.\n"
            ),
            "general/slack/vouching.md": _docs_page("Member Vouching", parent="Slack"),
        }
        with self.checkout(tree) as checkout:
            by_key = {item.key: item for item in parser.discover(checkout, source)}
            self.assertEqual(
                by_key["general/slack/linkedin-verification"].data["parent_key"],
                "general/slack",
            )
            self.assertEqual(
                by_key["general/slack/linkedin-verification"].data["record"]["grand_parent"],
                "General",
            )
            # Even without grand_parent, longest shared path prefix disambiguates.
            self.assertEqual(by_key["general/slack/vouching"].data["parent_key"], "general/slack")
            self.assertEqual(
                by_key["courses/zoomcamp-logistics/slack"].data["parent_key"],
                "courses/zoomcamp-logistics/communication",
            )

    def test_discover_resolves_liquid_relative_url_image_references(self) -> None:
        # The real source repository always wraps an image ``src`` in Jekyll's
        # ``relative_url`` filter, writing the checkout-root-relative asset path
        # in single or double quotes inside the ``{{ ... }}`` expression.
        source = _source("dtc-docs")
        parser = get_parser("docs")
        tree = {
            "courses/data-engineering-zoomcamp/project.md": _docs_page(
                "Project",
                body=(
                    "A paragraph.\n\n"
                    "<img src=\"{{ '/assets/images/data-engineering-zoomcamp/certificate.png' "
                    '| relative_url }}" alt="Certificate" width="60%">\n'
                ),
            ),
            "assets/images/data-engineering-zoomcamp/certificate.png": b"png-bytes",
        }
        with self.checkout(tree) as checkout:
            (item,) = parser.discover(checkout, source)
            self.assertEqual(
                item.data["record"]["images"],
                ["assets/images/data-engineering-zoomcamp/certificate.png"],
            )

    def test_upsert_is_checksum_stable_and_uploads_referenced_images(self) -> None:
        source = _source("dtc-docs")
        parser = get_parser("docs")
        tree = {
            "general/deep-dive.md": _docs_page(
                "Deep Dive", body="A paragraph.\n\n![Diagram](images/diagram.png)\n"
            ),
            "general/images/diagram.png": b"png-bytes",
        }
        with self.checkout(tree) as checkout:
            items = parser.discover(checkout, source)
            result = parser.upsert(items[0], source, media_store())
            self.assertEqual(result.action, "created")
            stored = KnowledgeBasePage.objects.get(section=SECTION_DOCS, slug="general/deep-dive")
            self.assertEqual(stored.public_path, "/docs/general/deep-dive/")
            self.assertEqual(stored.get_absolute_url(), "/docs/general/deep-dive/")
            self.assertTrue(stored.record["edit_url"].endswith("general/deep-dive.md"))
            self.assertEqual(stored.record["has_toc"], True)
            # The site rendered this body; the package stored that HTML instead
            # of rendering the markdown itself.
            self.assertEqual(stored.body_html_source, BODY_HTML_SITE)
            self.assertIn("<p>A paragraph.</p>", stored.body_html)
            self.assertEqual(parser.upsert(items[0], source, media_store()).action, "unchanged")
            self.assertEqual(parser.soft_delete_missing({"other"}, source), 1)
            self.assertFalse(
                KnowledgeBasePage.objects.filter(
                    section=SECTION_DOCS, status=STATUS_PUBLISHED
                ).exists()
            )

    def test_hub_card_front_matter_is_stored_and_a_listed_title_must_exist(self) -> None:
        source = _source("dtc-docs")
        parser = get_parser("docs")
        courses = (
            b"---\ntitle: Courses\nhub_card_pages:\n  - Curriculum\n  - Project\n---\n\nBody.\n"
        )
        course = b"---\ntitle: Some Zoomcamp\nparent: Courses\nhub_card: true\n---\n\nBody.\n"
        tree = {
            "courses/index.md": courses,
            "courses/some/index.md": course,
            "courses/some/curriculum.md": _docs_page("Curriculum", parent="Some Zoomcamp"),
            "courses/some/project.md": _docs_page("Project", parent="Some Zoomcamp"),
        }
        with self.checkout(tree) as checkout:
            items = {item.key: item for item in parser.discover(checkout, source)}
            self.assertEqual(
                items["courses"].data["record"]["hub_card_pages"], ["Curriculum", "Project"]
            )
            self.assertTrue(items["courses/some"].data["record"]["hub_card"])
            self.assertFalse(items["courses/some/project"].data["record"]["hub_card"])

        del tree["courses/some/project.md"]
        with (
            self.checkout(tree) as checkout,
            self.assertRaisesRegex(ContentParserError, "no hub card page has"),
        ):
            parser.discover(checkout, source)

    def test_rejects_colliding_public_paths(self) -> None:
        source = _source("dtc-docs")
        parser = get_parser("docs")
        tree = {
            "general/deep-dive.md": _docs_page("Deep Dive"),
            "general/deep-dive/index.md": _docs_page("Deep Dive Too"),
        }
        with self.checkout(tree) as checkout:
            with self.assertRaises(ContentParserError):
                parser.discover(checkout, source)


def _faq_course_metadata() -> bytes:
    return (
        b"course: test-zoomcamp\n"
        b'course_name: "Test Zoomcamp"\n'
        b"slack_channel: course-test\n"
        b"sections:\n"
        b"- id: general\n"
        b'  name: "General"\n'
        b"- id: empty\n"
        b'  name: "Empty Section"\n'
    )


def _faq_question(
    sort_order: int, question_id: str, slug: str, body: bytes = b"An answer.\n"
) -> bytes:
    frontmatter = (
        f"id: {question_id}\n"
        f"question: 'Question {sort_order} about {slug}'\n"
        f"sort_order: {sort_order}\n"
    ).encode()
    if b"IMAGE" in body:
        frontmatter += (
            b"images:\n"
            b"- description: 'shot'\n"
            b"  id: image_1\n" + f"  path: images/test-zoomcamp/{slug}.png\n".encode()
        )
    return b"---\n" + frontmatter + b"---\n\n" + body


class FaqParserTests(_CheckoutCase):
    def setUp(self) -> None:
        super().setUp()
        # The reference data seeds the synced FAQ rows the catalogue reads;
        # the parser contract tests exercise their own synced state from empty.
        SyncedDocument.objects.filter(source__slug="dtc-faq").delete()

    def test_discover_builds_course_tree_and_drops_empty_sections(self) -> None:
        source = _source("dtc-faq")
        parser = get_parser("faq")
        tree = {
            "_questions/test-zoomcamp/_metadata.yaml": _faq_course_metadata(),
            "_questions/test-zoomcamp/general/01_1234567890_first-q.md": _faq_question(
                1, "1234567890", "first-q"
            ),
            "_questions/test-zoomcamp/general/02_0987654321_second-q.md": _faq_question(
                2, "0987654321", "second-q"
            ),
            "_questions/test-zoomcamp/empty/.keep": b"",
        }
        with self.checkout(tree) as checkout:
            items = parser.discover(checkout, source)
            self.assertEqual([item.key for item in items], ["test-zoomcamp"])
            record = items[0].data["record"]
            self.assertEqual(record["course_name"], "Test Zoomcamp")
            self.assertEqual([section["id"] for section in record["sections"]], ["general"])
            self.assertEqual(
                [question["id"] for question in record["sections"][0]["questions"]],
                ["1234567890", "0987654321"],
            )
            self.assertEqual(record["sections"][0]["questions"][0]["slug"], "first-q")

    def test_upsert_uploads_declared_images_and_is_checksum_stable(self) -> None:
        source = _source("dtc-faq")
        parser = get_parser("faq")
        tree = {
            "_questions/test-zoomcamp/_metadata.yaml": _faq_course_metadata(),
            "_questions/test-zoomcamp/general/01_1234567890_first-q.md": _faq_question(
                1,
                "1234567890",
                "first-q",
                body=b"See the shot.\n\n<{IMAGE:image_1}>\n",
            ),
            "images/test-zoomcamp/first-q.png": b"png-bytes",
        }
        with self.checkout(tree) as checkout:
            items = parser.discover(checkout, source)
            result = parser.upsert(items[0], source, media_store())
            self.assertEqual(result.action, "created")
            stored = SyncedDocument.objects.get(source=source, content_kind="faq")
            self.assertEqual(stored.public_path, faq_course_path("test-zoomcamp"))
            self.assertEqual(
                stored.record["sections"][0]["questions"][0]["images"][0]["path"],
                "images/test-zoomcamp/first-q.png",
            )
            self.assertEqual(parser.upsert(items[0], source, media_store()).action, "unchanged")
            self.assertEqual(parser.soft_delete_missing({"other"}, source), 1)
            self.assertFalse(SyncedDocument.objects.filter(source=source).exists())


def _wiki_page(title: str, body: str) -> bytes:
    return (
        f"---\ntitle: {title}\nsummary: A test page.\ntags:\n- testing\n---\n\n{body}\n"
    ).encode()


def _wiki_graph() -> bytes:
    import json

    return json.dumps(
        {
            "generated_at": "2024-05-01T00:00:00Z",
            "counts": {"guides": 0},
            "nodes": [
                {
                    "id": "wiki:hello-wiki",
                    "collection": "wiki",
                    "title": "Hello Wiki",
                    "type": "page",
                    "url": "/wiki/hello-wiki",
                },
                {
                    "id": "podcast:_s3e11_test-episode",
                    "collection": "podcast",
                    "title": "A test episode",
                    "type": "episode",
                    "url": "https://datatalks.club/podcast/test-episode",
                },
            ],
            "links": [
                {
                    "kind": "citation",
                    "source": "wiki:hello-wiki",
                    "target": "podcast:_s3e11_test-episode",
                    "weight": 1,
                }
            ],
        }
    ).encode()


def _wiki_search(fragment: str = "section-one", segment: str = "Section One") -> bytes:
    import json

    return json.dumps(
        {
            "docs": [
                {
                    "id": "hello-wiki",
                    "document_type": "wiki",
                    "title": "Hello Wiki",
                    "url": f"/wiki/hello-wiki#{fragment}",
                    "segment_title": segment,
                    "text": "Body text.",
                },
                {
                    "id": "episode",
                    "document_type": "podcast",
                    "title": "A test episode",
                    "url": "/podcast/s3e11/test-episode.html",
                    "episode_slug": "test-episode",
                    "text": "Episode text.",
                },
            ]
        }
    ).encode()


def _synced_row(source, content_kind: str, slug: str, public_path: str) -> SyncedDocument:
    return SyncedDocument.objects.create(
        source=source,
        content_kind=content_kind,
        stable_key=slug,
        slug=slug,
        title=slug,
        public_path=public_path,
        source_path=f"{content_kind}/{slug}",
        checksum="a" * 64,
    )


class PodwikiParserTests(_CheckoutCase):
    def setUp(self) -> None:
        super().setUp()
        # The reference data seeds the wiki rows the catalogue reads; the
        # parser contract tests exercise their own synced state from empty.
        SyncedDocument.objects.filter(source__slug="dtc-podwiki").delete()
        KnowledgeBasePage.objects.filter(section=SECTION_WIKI).delete()

    def _entities(self, podcast_slug: str = "test-episode") -> None:
        entities = _source("dtc-content-entities")
        _synced_row(entities, "podcast", podcast_slug, f"/podcast/s3e11/{podcast_slug}.html")
        _synced_row(entities, "book", "fixture-book", "/books/fixture-book.html")
        _synced_row(entities, "people", "fixture-person", "/people/fixture-person.html")

    def test_discover_builds_pages_and_singletons_from_other_rows(self) -> None:
        source = _source("dtc-podwiki")
        self._entities()
        parser = get_parser("wiki")
        tree = {
            "_wiki/hello-wiki.md": _wiki_page(
                "Hello Wiki",
                "Intro citing [[Hello Second]] and [[cite:test-episode]] "
                "plus [[person:fixture-person]].\n\n"
                "## Section One\n\nBody text.",
            ),
            "_wiki/hello-second.md": _wiki_page("Hello Second", "Second page."),
            "_data/wiki_dates.yml": b'hello-wiki:\n  modified: "2026-12-01"\n',
            "_wiki/nested/deep.md": _wiki_page("Nested Page", "Not a wiki page."),
            "graph/graph.json": _wiki_graph(),
            "search/search-corpus.json": _wiki_search(),
            "assets/og-default.png": b"\x89PNG\r\n\x1a\npng-bytes",
            "_course_wiki/archive-note.md": b"---\ntitle: Archive Note\n---\nBody.\n",
            "_course_wiki/another-note.md": b"---\ntitle: Another\n---\nBody.\n",
            "_course_wiki/nested/ignored.md": b"---\ntitle: Ignored\n---\nBody.\n",
            "skills/some-skill/SKILL.md": b"Skill body.\n",
            "skills/some-skill/README.md": b"Not the skill page.\n",
        }
        with self.checkout(tree) as checkout:
            items = parser.discover(checkout, source)
            self.assertEqual(
                [item.key for item in items],
                [
                    "hello-second",
                    "hello-wiki",
                    "$wiki_graph",
                    "$wiki_search",
                    "$wiki_assets",
                    "$wiki_course_archive",
                ],
            )
            page = items[1].data["record"]
            self.assertEqual(page["last_updated"], "2026-12-01")
            self.assertNotIn("last_updated", items[0].data["record"])
            self.assertEqual(page["public_path"], "/wiki/hello-wiki")
            self.assertEqual(page["fragment_ids"], ["section-one"])
            self.assertEqual(
                [
                    (block["kind"], block.get("id"))
                    for block in page["blocks"]
                    if block["kind"] == "heading"
                ],
                [("heading", "section-one")],
            )
            self.assertEqual(
                sorted(relation["type"] for relation in page["relations"]),
                ["citation", "person", "wiki"],
            )
            relations = {relation["type"]: relation for relation in page["relations"]}
            self.assertEqual(relations["wiki"]["href"], "/wiki/hello-second")
            self.assertEqual(relations["citation"]["href"], "/podcast/s3e11/test-episode.html")
            self.assertEqual(relations["person"]["href"], "/people/fixture-person.html")
            archive = items[5].data["record"]
            self.assertEqual(
                archive,
                {
                    "archive_origin": "https://datatalksclub.github.io/podwiki",
                    "course_wiki": ["another-note", "archive-note"],
                    "pages": ["skills/some-skill/SKILL"],
                },
            )
            graph = items[2].data["record"]
            self.assertEqual(graph["counts"], {"guides": 0, "nodes": 2, "links": 1, "podcasts": 1})
            self.assertEqual(
                [node["url"] for node in graph["nodes"]],
                ["/wiki/hello-wiki", "/podcast/s3e11/test-episode.html"],
            )

        tree["_data/wiki_dates.yml"] = b"hello-wiki:\n  modified: 2026-12-02\n"
        with self.checkout(tree) as checkout:
            refreshed = parser.discover(checkout, source)
        self.assertEqual(refreshed[1].data["record"]["last_updated"], "2026-12-02")
        self.assertNotEqual(refreshed[1].data["checksum"], items[1].data["checksum"])
        self.assertEqual(refreshed[0].data["checksum"], items[0].data["checksum"])

    def test_graph_keeps_episode_and_topic_link_for_canonical_podcast_url(self) -> None:
        source = _source("dtc-podwiki")
        self._entities()
        canonical_url = "/podcast/s03/e11-test-episode"
        SyncedDocument.objects.filter(
            source__slug="dtc-content-entities", content_kind="podcast", stable_key="test-episode"
        ).update(public_path=canonical_url)
        graph_source = _wiki_graph().replace(
            b"https://datatalks.club/podcast/test-episode",
            f"https://datatalks.club{canonical_url}".encode(),
        )
        tree = {
            "_wiki/hello-wiki.md": _wiki_page(
                "Hello Wiki", "A section.\n\n## Section One\n\nBody text."
            ),
            "graph/graph.json": graph_source,
            "search/search-corpus.json": _wiki_search().replace(
                b"/podcast/s3e11/test-episode.html", canonical_url.encode()
            ),
            "assets/og-default.png": b"\x89PNG\r\n\x1a\npng-bytes",
        }
        with self.checkout(tree) as checkout:
            items = get_parser("wiki").discover(checkout, source)

        graph = next(item.data["record"] for item in items if item.key == "$wiki_graph")
        self.assertEqual(graph["counts"], {"guides": 0, "nodes": 2, "links": 1, "podcasts": 1})
        self.assertEqual(
            [node["url"] for node in graph["nodes"]],
            ["/wiki/hello-wiki", canonical_url],
        )
        self.assertEqual(graph["links"][0]["target"], "podcast:_s3e11_test-episode")

    def test_upsert_writes_pages_and_singletons_checksum_stably(self) -> None:
        source = _source("dtc-podwiki")
        self._entities()
        parser = get_parser("wiki")
        tree = {
            "_wiki/hello-wiki.md": _wiki_page(
                "Hello Wiki", "A section.\n\n## Section One\n\nBody text."
            ),
            "graph/graph.json": _wiki_graph(),
            "search/search-corpus.json": _wiki_search(),
            "assets/og-default.png": b"\x89PNG\r\n\x1a\npng-bytes",
        }
        with self.checkout(tree) as checkout:
            items = parser.discover(checkout, source)
            for item in items:
                result = parser.upsert(item, source, media_store())
                self.assertEqual(result.action, "created")
        # The pages are knowledge base rows; only the three singletons -- the
        # graph, the search corpus and the declared asset paths -- stay synced
        # documents.
        self.assertEqual(
            sorted(
                SyncedDocument.objects.filter(source=source).values_list(
                    "content_kind", "stable_key"
                )
            ),
            [
                ("wiki_assets", "wiki_assets"),
                ("wiki_course_archive", "wiki_course_archive"),
                ("wiki_graph", "wiki_graph"),
                ("wiki_search", "wiki_search"),
            ],
        )
        stored = KnowledgeBasePage.objects.get(section=SECTION_WIKI, slug="hello-wiki")
        self.assertEqual(stored.get_absolute_url(), "/wiki/hello-wiki")
        self.assertEqual(stored.title, "Hello Wiki")
        self.assertEqual(stored.record["fragment_ids"], ["section-one"])
        self.assertIsNone(stored.parent_id)
        graph = SyncedDocument.objects.get(source=source, content_kind="wiki_graph")
        self.assertEqual(graph.public_path, "/-/podwiki/wiki_graph")
        self.assertEqual(graph.slug, "")
        assets = SyncedDocument.objects.get(source=source, content_kind="wiki_assets")
        self.assertEqual(list(assets.record["wiki_assets"]), ["/wiki/assets/og-default.png"])
        with self.checkout(tree) as checkout:
            for item in parser.discover(checkout, source):
                self.assertEqual(parser.upsert(item, source, media_store()).action, "unchanged")
        self.assertEqual(parser.soft_delete_missing(set(), source), 5)
        self.assertFalse(SyncedDocument.objects.filter(source=source).exists())
        self.assertFalse(
            KnowledgeBasePage.objects.filter(section=SECTION_WIKI, status=STATUS_PUBLISHED).exists()
        )

    def test_withdrawn_podcasts_drop_from_graph_and_search(self) -> None:
        source = _source("dtc-podwiki")
        self._entities(podcast_slug="other-episode")
        parser = get_parser("wiki")
        tree = {
            "_wiki/hello-wiki.md": _wiki_page(
                "Hello Wiki", "A section.\n\n## Section One\n\nBody text."
            ),
            "graph/graph.json": _wiki_graph(),
            "search/search-corpus.json": _wiki_search(),
            "assets/og-default.png": b"\x89PNG\r\n\x1a\npng-bytes",
        }
        with self.checkout(tree) as checkout:
            items = parser.discover(checkout, source)
        by_key = {item.key: item.data["record"] for item in items}
        graph = by_key["$wiki_graph"]
        search = by_key["$wiki_search"]
        self.assertEqual(graph["counts"], {"guides": 0, "nodes": 1, "links": 0, "podcasts": 0})
        self.assertEqual([node["id"] for node in graph["nodes"]], ["wiki:hello-wiki"])
        self.assertEqual([document["id"] for document in search["docs"]], ["hello-wiki"])

    def test_course_wiki_and_event_nodes_drop_from_graph_and_search(self) -> None:
        """This site has no /course-wiki/ route and no way to resolve a wiki
        event citation to its own event page: both degrade like a podcast
        episode the catalogue does not publish, not a hard failure."""

        import json

        source = _source("dtc-podwiki")
        self._entities()
        parser = get_parser("wiki")
        graph = {
            "generated_at": "2024-05-01T00:00:00Z",
            "counts": {"guides": 0},
            "nodes": [
                {
                    "id": "wiki:hello-wiki",
                    "collection": "wiki",
                    "title": "Hello Wiki",
                    "type": "page",
                    "url": "/wiki/hello-wiki",
                },
                {
                    "id": "course:some-lesson",
                    "collection": "course_wiki",
                    "title": "Some Lesson",
                    "type": "course",
                    "url": "/course-wiki/some-lesson/",
                },
                {
                    "id": "event:some-webinar",
                    "collection": "event",
                    "title": "Some Webinar",
                    "type": "event",
                    "url": "https://www.youtube.com/watch?v=fixture-webinar",
                },
            ],
            "links": [
                {
                    "kind": "citation",
                    "source": "wiki:hello-wiki",
                    "target": "course:some-lesson",
                    "weight": 1,
                },
                {
                    "kind": "citation",
                    "source": "wiki:hello-wiki",
                    "target": "event:some-webinar",
                    "weight": 1,
                },
            ],
        }
        search = {
            "docs": [
                {
                    "id": "hello-wiki",
                    "document_type": "wiki",
                    "title": "Hello Wiki",
                    "url": "/wiki/hello-wiki#section-one",
                    "segment_title": "Section One",
                    "text": "Body text.",
                },
                {
                    "id": "course:some-lesson",
                    "document_type": "page",
                    "level": "course",
                    "title": "Some Lesson",
                    "url": "/course-wiki/some-lesson/",
                    "text": "Lesson notes.",
                },
                {
                    "id": "event:some-webinar",
                    "document_type": "page",
                    "level": "event",
                    "title": "Some Webinar",
                    "url": "https://www.youtube.com/watch?v=fixture-webinar",
                    "text": "Webinar notes.",
                },
            ]
        }
        tree = {
            "_wiki/hello-wiki.md": _wiki_page(
                "Hello Wiki", "A section.\n\n## Section One\n\nBody text."
            ),
            "graph/graph.json": json.dumps(graph).encode(),
            "search/search-corpus.json": json.dumps(search).encode(),
            "assets/og-default.png": b"\x89PNG\r\n\x1a\npng-bytes",
        }
        with self.checkout(tree) as checkout:
            items = parser.discover(checkout, source)
        by_key = {item.key: item.data["record"] for item in items}
        published_graph = by_key["$wiki_graph"]
        published_search = by_key["$wiki_search"]
        self.assertEqual(
            published_graph["counts"], {"guides": 0, "nodes": 1, "links": 0, "podcasts": 0}
        )
        self.assertEqual([node["id"] for node in published_graph["nodes"]], ["wiki:hello-wiki"])
        self.assertEqual([document["id"] for document in published_search["docs"]], ["hello-wiki"])

    def test_refuses_to_sync_without_the_entity_sources(self) -> None:
        source = _source("dtc-podwiki")
        # The reference data seeds the podcast, book and people rows the
        # catalogue reads; this contract needs a database that has synced
        # none of them.
        SyncedDocument.objects.filter(content_kind__in=("podcast", "book", "people")).delete()
        parser = get_parser("wiki")
        tree = {
            "_wiki/hello-wiki.md": _wiki_page(
                "Hello Wiki", "A section.\n\n## Section One\n\nBody text."
            ),
            "graph/graph.json": _wiki_graph(),
            "search/search-corpus.json": _wiki_search(),
            "assets/og-default.png": b"\x89PNG\r\n\x1a\npng-bytes",
        }
        with self.checkout(tree) as checkout:
            with self.assertRaises(ContentParserError):
                parser.discover(checkout, source)

    def test_rejects_fragments_the_page_does_not_render(self) -> None:
        source = _source("dtc-podwiki")
        self._entities()
        parser = get_parser("wiki")
        tree = {
            "_wiki/hello-wiki.md": _wiki_page(
                "Hello Wiki", "A section.\n\n## Section One\n\nBody text."
            ),
            "graph/graph.json": _wiki_graph(),
            "search/search-corpus.json": _wiki_search(
                fragment="missing-heading", segment="Missing Heading"
            ),
            "assets/og-default.png": b"\x89PNG\r\n\x1a\npng-bytes",
        }
        with self.checkout(tree) as checkout:
            with self.assertRaises(ContentParserError):
                parser.discover(checkout, source)

    def test_ignores_other_sources(self) -> None:
        other = _source("some-other-wiki")
        parser = get_parser("wiki")
        tree = {
            "_wiki/hello-wiki.md": _wiki_page(
                "Hello Wiki", "A section.\n\n## Section One\n\nBody text."
            ),
            "graph/graph.json": _wiki_graph(),
            "search/search-corpus.json": _wiki_search(),
            "assets/og-default.png": b"\x89PNG\r\n\x1a\npng-bytes",
        }
        with self.checkout(tree) as checkout:
            self.assertEqual(parser.discover(checkout, other), [])
            self.assertEqual(parser.soft_delete_missing(set(), other), 0)


def _platforms_yaml() -> bytes:
    return (
        b"platforms:\n"
        b"- provider: apple\n"
        b"  label: Apple Podcasts\n"
        b"  url: https://podcasts.apple.com/us/podcast/id1541710331\n"
        b"  dot: dot-bubble\n"
        b"- provider: spotify\n"
        b"  label: Spotify\n"
        b"  url: https://open.spotify.com/show/0pck8zuiXdI0OrCg86DAPy\n"
        b"  dot: dot-green\n"
    )


class PodcastPlatformsParserTests(_CheckoutCase):
    def setUp(self) -> None:
        super().setUp()
        # The reference data seeds the synced rows the catalogue reads; the
        # parser contract tests exercise their own synced state from empty.
        SyncedDocument.objects.filter(source__slug="dtc-content").delete()

    def test_discover_upsert_and_delete(self) -> None:
        source = _source("dtc-content")
        parser = get_parser("podcast_platforms")
        with self.checkout({"podcast-platforms.yaml": _platforms_yaml()}) as checkout:
            items = parser.discover(checkout, source)
            self.assertEqual([item.key for item in items], ["podcast_platforms"])
            record = items[0].data["record"]
            self.assertEqual(
                record["platforms"],
                [
                    {
                        "key": "apple",
                        "provider": "apple",
                        "label": "Apple Podcasts",
                        "title": "Apple Podcasts",
                        "url": "https://podcasts.apple.com/us/podcast/id1541710331",
                        "dot": "dot-bubble",
                    },
                    {
                        "key": "spotify",
                        "provider": "spotify",
                        "label": "Spotify",
                        "title": "Spotify",
                        "url": "https://open.spotify.com/show/0pck8zuiXdI0OrCg86DAPy",
                        "dot": "dot-green",
                    },
                ],
            )
            self.assertEqual(record["provenance"]["revision"], "a" * 40)
            result = parser.upsert(items[0], source, media_store())
        self.assertEqual(result.action, "created")
        stored = SyncedDocument.objects.get(source=source, content_kind="podcast_platforms")
        self.assertEqual(stored.stable_key, "podcast_platforms")
        self.assertEqual(stored.public_path, "/-/content/podcast_platforms")
        self.assertEqual(parser.soft_delete_missing(set(), source), 1)
        self.assertFalse(
            SyncedDocument.objects.filter(source=source, content_kind="podcast_platforms").exists()
        )

    def test_a_repository_without_the_catalog_publishes_no_platforms(self) -> None:
        source = _source("dtc-content")
        parser = get_parser("podcast_platforms")
        with self.checkout({"podcasts/s01/e01-x.yaml": b"slug: x\n"}) as checkout:
            self.assertEqual(parser.discover(checkout, source), [])
            self.assertEqual(parser.soft_delete_missing(set(), source), 0)

    def test_ignores_other_sources(self) -> None:
        other = _source("some-other-site")
        parser = get_parser("podcast_platforms")
        with self.checkout({"podcast-platforms.yaml": _platforms_yaml()}) as checkout:
            self.assertEqual(parser.discover(checkout, other), [])
            self.assertEqual(parser.soft_delete_missing(set(), other), 0)

    def test_a_catalog_that_cannot_be_published_is_rejected(self) -> None:
        source = _source("dtc-content")
        parser = get_parser("podcast_platforms")
        insecure = (
            b"platforms:\n"
            b"- provider: apple\n"
            b"  label: Apple Podcasts\n"
            b"  url: http://podcasts.apple.com/us/podcast/id1541710331\n"
            b"  dot: dot-bubble\n"
        )
        with self.checkout({"podcast-platforms.yaml": insecure}) as checkout:
            with self.assertRaises(ContentParserError):
                parser.discover(checkout, source)


def _slack_yaml() -> bytes:
    return (
        b"title: Synthetic Slack\n"
        b"lead: A synthetic lead.\n"
        b"proof: A synthetic proof.\n"
        b"benefits_intro: A synthetic intro.\n"
        b"benefits:\n"
        b"- title: Ask\n"
        b"  body: Ask a question.\n"
        b"  channels:\n"
        b'  - "#synthetic-general"\n'
        b'  - "#synthetic-random"\n'
        b"start_here: Say hi.\n"
        b"steps:\n"
        b"- {title: One, body: First.}\n"
        b"- {title: Two, body: Second.}\n"
        b"- {title: Three, body: Third.}\n"
        b"faq:\n"
        b"- {question: Is it free, answer: Yes.}\n"
        b"close_title: Join\n"
        b"close_text: Request access.\n"
    )


class SlackPageParserTests(_CheckoutCase):
    def setUp(self) -> None:
        super().setUp()
        # The reference data seeds the synced rows the catalogue reads; the
        # parser contract tests exercise their own synced state from empty.
        SyncedDocument.objects.filter(source__slug="dtc-content").delete()

    def test_discover_upsert_and_delete(self) -> None:
        source = _source("dtc-content")
        parser = get_parser("slack_page")
        with self.checkout({"slack.yaml": _slack_yaml()}) as checkout:
            items = parser.discover(checkout, source)
            self.assertEqual([item.key for item in items], ["slack"])
            record = items[0].data["record"]
            self.assertEqual(record["public_path"], "/slack")
            self.assertEqual(record["title"], "Synthetic Slack")
            self.assertEqual(record["lead"], "A synthetic lead.")
            self.assertEqual(
                record["benefits"][0]["channels"], ["#synthetic-general", "#synthetic-random"]
            )
            self.assertEqual([step["title"] for step in record["steps"]], ["One", "Two", "Three"])
            # The page has no FAQ; a source that still carries one syncs without it.
            self.assertNotIn("faq", record)
            self.assertEqual(record["provenance"]["revision"], "a" * 40)
            result = parser.upsert(items[0], source, media_store())
        self.assertEqual(result.action, "created")
        stored = SyncedDocument.objects.get(source=source, content_kind="slack_page")
        self.assertEqual(stored.stable_key, "slack")
        self.assertEqual(stored.slug, "slack")
        self.assertEqual(stored.title, "Synthetic Slack")
        self.assertEqual(stored.summary, "A synthetic lead.")
        self.assertEqual(parser.soft_delete_missing(set(), source), 1)
        self.assertFalse(
            SyncedDocument.objects.filter(source=source, content_kind="slack_page").exists()
        )

    def test_a_page_without_a_faq_list_is_published(self) -> None:
        source = _source("dtc-content")
        parser = get_parser("slack_page")
        without_faq = _slack_yaml().replace(b"faq:\n- {question: Is it free, answer: Yes.}\n", b"")
        self.assertNotIn(b"faq", without_faq)
        with self.checkout({"slack.yaml": without_faq}) as checkout:
            items = parser.discover(checkout, source)
        self.assertEqual([item.key for item in items], ["slack"])
        self.assertNotIn("faq", items[0].data["record"])

    def test_a_repository_without_the_page_publishes_no_row(self) -> None:
        source = _source("dtc-content")
        parser = get_parser("slack_page")
        with self.checkout({"slack/guidelines.md": b"# Guidelines\n"}) as checkout:
            self.assertEqual(parser.discover(checkout, source), [])
            self.assertEqual(parser.soft_delete_missing(set(), source), 0)

    def test_ignores_other_sources(self) -> None:
        other = _source("some-other-site")
        parser = get_parser("slack_page")
        with self.checkout({"slack.yaml": _slack_yaml()}) as checkout:
            self.assertEqual(parser.discover(checkout, other), [])
            self.assertEqual(parser.soft_delete_missing(set(), other), 0)

    def test_a_page_that_cannot_be_published_is_rejected(self) -> None:
        source = _source("dtc-content")
        parser = get_parser("slack_page")
        bad_channel = _slack_yaml().replace(b'"#synthetic-random"', b"synthetic-random")
        with self.checkout({"slack.yaml": bad_channel}) as checkout:
            with self.assertRaises(ContentParserError):
                parser.discover(checkout, source)


def _newsletter_yaml() -> bytes:
    return (
        b"title: Synthetic Newsletter\n"
        b"lead: A synthetic lead.\n"
        b"proof: A synthetic proof.\n"
        b"issue_intro: A synthetic intro.\n"
        b"issue_parts:\n"
        b"- {title: Events, body: Live events., example_title: Event example, example_url: https://example.invalid/archive/1/}\n"
        b"- {title: Reading, body: New posts., example_title: Post example, example_url: https://example.invalid/archive/2/}\n"
        b"community_note: A synthetic note.\n"
        b"faq:\n"
        b"- {question: Is it free, answer: Yes.}\n"
        b"close_title: Subscribe\n"
        b"close_text: Join the readers.\n"
    )


class NewsletterPageParserTests(_CheckoutCase):
    def setUp(self) -> None:
        super().setUp()
        SyncedDocument.objects.filter(source__slug="dtc-content").delete()

    def test_discover_upsert_and_delete(self) -> None:
        source = _source("dtc-content")
        parser = get_parser("newsletter_page")
        with self.checkout({"newsletter.yaml": _newsletter_yaml()}) as checkout:
            items = parser.discover(checkout, source)
            self.assertEqual([item.key for item in items], ["newsletter"])
            record = items[0].data["record"]
            self.assertEqual(record["public_path"], "/newsletter")
            self.assertEqual(record["title"], "Synthetic Newsletter")
            self.assertEqual(
                [part["title"] for part in record["issue_parts"]], ["Events", "Reading"]
            )
            self.assertEqual(
                [part["example_url"] for part in record["issue_parts"]],
                ["https://example.invalid/archive/1/", "https://example.invalid/archive/2/"],
            )
            self.assertEqual(record["faq"], [{"question": "Is it free", "answer": "Yes."}])
            result = parser.upsert(items[0], source, media_store())
        self.assertEqual(result.action, "created")
        stored = SyncedDocument.objects.get(source=source, content_kind="newsletter_page")
        self.assertEqual((stored.stable_key, stored.slug), ("newsletter", "newsletter"))
        self.assertEqual(stored.summary, "A synthetic lead.")
        self.assertEqual(parser.soft_delete_missing(set(), source), 1)

    def test_a_repository_without_the_page_publishes_no_row(self) -> None:
        source = _source("dtc-content")
        parser = get_parser("newsletter_page")
        with self.checkout({"slack.yaml": _slack_yaml()}) as checkout:
            self.assertEqual(parser.discover(checkout, source), [])

    def test_an_issue_part_with_a_bad_shape_is_rejected(self) -> None:
        source = _source("dtc-content")
        parser = get_parser("newsletter_page")
        for bad in (
            _newsletter_yaml().replace(b"example_url: https://", b"example_url: /relative/"),
            _newsletter_yaml().replace(b"example_title: Event example,", b""),
            _newsletter_yaml().replace(b"example_title: Post example, ", b""),
        ):
            with self.checkout({"newsletter.yaml": bad}) as checkout:
                with self.assertRaises(ContentParserError):
                    parser.discover(checkout, source)


class ConsultingPageParserTests(_CheckoutCase):
    page_yaml = b"""
title: Example Consulting
definition: Example consulting practice
delivery: The founder delivers the work personally.
availability: Consulting slots in 2027.
problems_heading: What can I help with?
services:
  - heading: Prototype delivery
    examples:
      - Take an idea into production
  - heading: System reliability
    examples:
      - Improve an existing system
  - heading: Team tooling
    examples:
      - Work with coding agents
process_heading: How do we work together?
process: Agree on the key metrics.
limits_heading: What are the limits?
limits: A small number of engagements.
audience_heading: Who do I work with?
audience: Companies worldwide.
cta_label: Consulting form
cta_url: https://docs.google.com/forms/d/e/example/viewform
last_updated: '2026-12-27'
"""

    def test_published_page_renders_at_its_canonical_url(self) -> None:
        source = _source("dtc-content")
        parser = get_parser("consulting_page")
        self.assertEqual(self.client.get("/consulting").status_code, 404)
        with self.checkout({"consulting.yaml": self.page_yaml}) as checkout:
            (item,) = parser.discover(checkout, source)
            self.assertEqual(parser.upsert(item, source, media_store()).action, "created")

        response = self.client.get("/consulting")
        self.assertContains(response, '<h1 class="page-title">Example Consulting</h1>')
        self.assertContains(response, "The founder delivers the work personally.")
        for position, (heading, example) in enumerate(
            (
                ("Prototype delivery", "Take an idea into production"),
                ("System reliability", "Improve an existing system"),
                ("Team tooling", "Work with coding agents"),
            ),
            start=1,
        ):
            section = f"consulting-service-{position}"
            self.assertContains(
                response,
                f"""
                <section aria-labelledby="{section}">
                  <h3 id="{section}">{heading}</h3>
                  <ul class="consulting-examples"><li>{example}</li></ul>
                </section>
                """,
                html=True,
                count=1,
            )
        self.assertContains(response, "Companies worldwide.")
        self.assertContains(
            response, 'href="https://docs.google.com/forms/d/e/example/viewform"', count=1
        )
        self.assertContains(response, '<time datetime="2026-12-27">27 December 2026</time>')
        self.assertContains(
            response, '<link rel="canonical" href="https://datatalks.club/consulting">'
        )
        self.assertRedirects(
            self.client.get("/consulting/?ref=test"), "/consulting?ref=test", status_code=301
        )
        self.assertEqual(self.client.post("/consulting").status_code, 405)
        self.assertContains(
            self.client.get("/sitemaps/main.xml"),
            "<loc>https://datatalks.club/consulting</loc><lastmod>2026-12-27</lastmod>",
        )

        self.assertEqual(parser.soft_delete_missing(set(), source), 1)
        self.assertEqual(self.client.get("/consulting").status_code, 404)
        self.assertNotContains(self.client.get("/sitemaps/main.xml"), "/consulting")

    def test_previous_source_can_sync_before_the_editorial_update(self) -> None:
        source = _source("dtc-content")
        parser = get_parser("consulting_page")
        header, service_block = self.page_yaml.split(b"services:\n", 1)
        _, footer = service_block.split(b"process_heading:", 1)
        previous = (
            header + b"problems:\n  - Take an idea into production\nprocess_heading:" + footer
        )
        with self.checkout({"consulting.yaml": previous}) as checkout:
            (item,) = parser.discover(checkout, source)
        self.assertEqual(item.data["record"]["services"], [])
        self.assertEqual(item.data["record"]["title"], "Example Consulting")

    def test_invalid_page_fields_are_rejected(self) -> None:
        source = _source("dtc-content")
        parser = get_parser("consulting_page")
        for bad in (
            self.page_yaml.replace(b"2026-12-27", b"2026-02-31"),
            self.page_yaml.replace(b"/viewform", b"/edit"),
            self.page_yaml.replace(b"examples:", b"unexpected:", 1),
        ):
            with self.checkout({"consulting.yaml": bad}) as checkout:
                with self.assertRaises(ContentParserError):
                    parser.discover(checkout, source)


def _course_yaml(editions: bytes = b"", title: str = "Data Engineering Zoomcamp") -> bytes:
    catalog = b"catalog:\n  editions:\n" + editions if editions else b""
    return (
        b"schema_version: 2\n"
        b"slug: de-zoomcamp\n" + f"title: {title}\n".encode() + b"current_cohort: '2026'\n"
        b"cohorts:\n"
        b"- identifier: '2026'\n"
        b"  content: root\n" + catalog
    )


_EDITION_2026 = (
    b"    - slug: de-zoomcamp-2026\n"
    b"      finished: false\n"
    b"      homework_count: 8\n"
    b"      project_count: 3\n"
    b'      first_deadline: "2026-01-26T23:59:59+00:00"\n'
    b'      last_deadline: "2026-05-04T23:00:00+00:00"\n'
)
_EDITION_2025 = (
    b"    - slug: de-zoomcamp-2025\n"
    b"      finished: true\n"
    b"      homework_count: 7\n"
    b"      project_count: 3\n"
    b"      first_deadline: 2025-02-03T23:59:59+00:00\n"
    b"      last_deadline: 2025-06-02T23:59:59+00:00\n"
)


class CourseCatalogParserTests(_CheckoutCase):
    def setUp(self) -> None:
        super().setUp()
        SyncedDocument.objects.filter(
            source__slug__in=COURSE_SOURCE_SLUGS, content_kind="course"
        ).delete()

    def test_discover_upsert_and_delete(self) -> None:
        source = _source("de-zoomcamp")
        parser = get_parser("course")
        with self.checkout(
            {"course.yaml": _course_yaml(_EDITION_2026 + _EDITION_2025)}
        ) as checkout:
            items = parser.discover(checkout, source)
            self.assertEqual([item.key for item in items], ["de-zoomcamp-2026", "de-zoomcamp-2025"])
            first = items[0].data["record"]
            self.assertEqual(first["slug"], "de-zoomcamp-2026")
            self.assertEqual(first["public_path"], "/courses/de-zoomcamp/2026")
            self.assertEqual(first["title"], "Data Engineering Zoomcamp 2026")
            self.assertFalse(first["finished"])
            self.assertEqual(first["homework_count"], 8)
            self.assertEqual(first["project_count"], 3)
            self.assertEqual(first["first_deadline"], "2026-01-26T23:59:59+00:00")
            self.assertEqual(first["last_deadline"], "2026-05-04T23:00:00+00:00")
            # The de-zoomcamp engine source is seeded by the reference data
            # with its real repository name; provenance follows the source.
            self.assertEqual(first["provenance"]["repository"], source.repo_name)
            self.assertEqual(first["provenance"]["source_path"], "course.yaml")
            self.assertEqual(first["provenance"]["revision"], "a" * 40)
            # An unquoted YAML timestamp arrives as a datetime and is
            # normalized to the same ISO form the reviewed records carry.
            self.assertEqual(items[1].data["record"]["first_deadline"], "2025-02-03T23:59:59+00:00")
            self.assertTrue(items[1].data["record"]["finished"])
            for item in items:
                result = parser.upsert(item, source, media_store())
            self.assertEqual(result.action, "created")
        stored = SyncedDocument.objects.filter(source=source, content_kind="course")
        self.assertEqual(stored.count(), 2)
        self.assertEqual(
            sorted(row.slug for row in stored), ["de-zoomcamp-2025", "de-zoomcamp-2026"]
        )
        self.assertEqual(parser.soft_delete_missing({"de-zoomcamp-2026"}, source), 1)
        self.assertEqual(
            [
                row.slug
                for row in SyncedDocument.objects.filter(source=source, content_kind="course")
            ],
            ["de-zoomcamp-2026"],
        )

    def test_an_edition_title_is_authored_not_derived_when_declared(self) -> None:
        source = _source("de-zoomcamp")
        parser = get_parser("course")
        titled = _EDITION_2026.replace(
            b"      finished: false\n",
            b"      finished: false\n"
            b"      title: Data Engineering Zoomcamp 2026 (January cohort)\n",
        )
        with self.checkout({"course.yaml": _course_yaml(titled)}) as checkout:
            items = parser.discover(checkout, source)
        self.assertEqual(
            items[0].data["record"]["title"], "Data Engineering Zoomcamp 2026 (January cohort)"
        )

    def test_a_repository_without_a_catalog_publishes_no_editions(self) -> None:
        source = _source("de-zoomcamp")
        parser = get_parser("course")
        with self.checkout({"course.yaml": _course_yaml(), "README.md": b"# Course\n"}) as checkout:
            self.assertEqual(parser.discover(checkout, source), [])
            self.assertEqual(parser.soft_delete_missing(set(), source), 0)

    def test_ignores_other_sources(self) -> None:
        other = _source("some-other-site")
        parser = get_parser("course")
        with self.checkout({"course.yaml": _course_yaml(_EDITION_2026)}) as checkout:
            self.assertEqual(parser.discover(checkout, other), [])
            self.assertEqual(parser.soft_delete_missing(set(), other), 0)

    def test_a_catalog_that_cannot_be_published_is_rejected(self) -> None:
        source = _source("de-zoomcamp")
        parser = get_parser("course")
        rejects = {
            "missing required field": _course_yaml(
                _EDITION_2026.replace(b"      project_count: 3\n", b"")
            ),
            "slug without a year": _course_yaml(
                _EDITION_2026.replace(b"de-zoomcamp-2026", b"de-zoomcamp-self-paced")
            ),
            "non-boolean finished": _course_yaml(
                _EDITION_2026.replace(b"finished: false", b"finished: maybe")
            ),
            "duplicate edition": _course_yaml(_EDITION_2026 + _EDITION_2026),
            "unparseable deadline": _course_yaml(
                _EDITION_2026.replace(b'"2026-05-04T23:00:00+00:00"', b'"sometime in may"')
            ),
            "negative count": _course_yaml(
                _EDITION_2026.replace(b"homework_count: 8", b"homework_count: -1")
            ),
            "unknown field": _course_yaml(
                _EDITION_2026.replace(
                    b"      project_count: 3\n", b"      project_count: 3\n      extra: x\n"
                )
            ),
            "empty editions": _course_yaml() + b"catalog:\n  editions: []\n",
            "stray catalog key": _course_yaml(_EDITION_2026).replace(
                b"catalog:\n", b"catalog:\n  note: x\n"
            ),
        }
        for label, yaml_bytes in rejects.items():
            with self.subTest(label=label):
                with self.checkout({"course.yaml": yaml_bytes}) as checkout:
                    with self.assertRaises(ContentParserError):
                        parser.discover(checkout, source)


class RegistrationTests(unittest.TestCase):
    def test_site_parsers_are_registered(self) -> None:
        self.assertEqual(type(get_parser("article")).__name__, "ArticlesParser")
        self.assertEqual(type(get_parser("people")).__name__, "PeopleParser")
        self.assertEqual(type(get_parser("podcast")).__name__, "PodcastsParser")
        self.assertEqual(type(get_parser("book")).__name__, "BooksParser")
        self.assertEqual(type(get_parser("docs")).__name__, "DocsParser")
        self.assertEqual(type(get_parser("faq")).__name__, "FaqParser")
        self.assertEqual(type(get_parser("wiki")).__name__, "PodwikiParser")
        self.assertEqual(type(get_parser("media")).__name__, "MediaParser")
        self.assertEqual(type(get_parser("podcast_platforms")).__name__, "PodcastPlatformsParser")
        self.assertEqual(type(get_parser("slack_page")).__name__, "SlackPageParser")
        self.assertEqual(type(get_parser("newsletter_page")).__name__, "NewsletterPageParser")
        self.assertEqual(type(get_parser("course")).__name__, "CourseCatalogParser")


def _git_repository(tree: dict[str, bytes]) -> Path:
    root = _write_tree(tree)
    subprocess.run(("git", "init", "-q", str(root)), check=True)
    _git_commit(root)
    return root


def _git_commit(root: Path) -> str:
    identity = ("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid")
    subprocess.run(("git", "-C", str(root), "add", "-A"), check=True)
    subprocess.run(
        ("git", "-C", str(root), *identity, "commit", "-q", "--allow-empty", "-m", "fixture"),
        check=True,
    )
    return subprocess.run(
        ("git", "-C", str(root), "rev-parse", "HEAD"),
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


class SyncOrchestrationBoundaryTests(TestCase):
    """The supported sync boundary, ``sync_content_source``, over a local checkout.

    These carry the still-live guarantees of the retired staged verifier
    (issue #427): source-local create/update/delete, checksum and revision
    provenance, idempotence, fail-closed invalid input, and no deletion across
    sources. The checkout is a synthetic local Git repository, so no network
    and no operator staging tree is involved.
    """

    def setUp(self) -> None:
        super().setUp()
        SyncedDocument.objects.filter(source__slug="dtc-content").delete()
        self.source = _source("dtc-content")
        self.other = _source("some-other-site")
        self.tree = {
            "articles/2024-03-07-hello-world.md": _article_markdown().encode(),
            "articles/2024-03-08-second-post.md": _article_markdown()
            .replace("Hello World", "Second Post")
            .encode(),
            "images/posts/hello-world/cover.png": _png(b"cover"),
        }
        self.repository = _git_repository(self.tree)

    def _sync(self) -> SyncLog:
        log = sync_content_source(self.source, repo_dir=self.repository, force=True)
        self.source.refresh_from_db()
        return log

    def _articles(self) -> dict[str, str]:
        rows = SyncedDocument.objects.filter(source=self.source, content_kind="article")
        return dict(rows.values_list("stable_key", "checksum"))

    def _write(self, relative: str, payload: bytes | None) -> str:
        path = self.repository / relative
        if payload is None:
            path.unlink()
        else:
            path.write_bytes(payload)
        return _git_commit(self.repository)

    def test_create_update_delete_with_provenance_and_idempotence(self) -> None:
        log = self._sync()
        first_commit = log.commit_sha
        self.assertEqual(log.status, SyncStatus.SUCCESS, log.errors)
        self.assertEqual(self.source.last_synced_commit, first_commit)
        self.assertEqual(set(self._articles()), {"hello-world", "second-post"})
        stored = SyncedDocument.objects.get(source=self.source, stable_key="hello-world")
        self.assertEqual(stored.record["provenance"]["revision"], first_commit)
        self.assertEqual(stored.source_path, "articles/2024-03-07-hello-world.md")
        before = self._articles()

        log = self._sync()
        self.assertEqual(log.status, SyncStatus.SUCCESS, log.errors)
        self.assertEqual((log.items_created, log.items_updated, log.items_deleted), (0, 0, 0))
        self.assertEqual(self._articles(), before)

        changed = _article_markdown().replace("A first paragraph.", "An edited paragraph.")
        self._write("articles/2024-03-07-hello-world.md", changed.encode())
        second_commit = self._write("articles/2024-03-08-second-post.md", None)
        log = self._sync()
        self.assertEqual(log.status, SyncStatus.SUCCESS, log.errors)
        self.assertEqual(self.source.last_synced_commit, second_commit)
        self.assertEqual(set(self._articles()), {"hello-world"})
        self.assertNotEqual(self._articles()["hello-world"], before["hello-world"])
        stored.refresh_from_db()
        self.assertEqual(stored.record["provenance"]["revision"], second_commit)

    def test_invalid_input_leaves_the_existing_rows_and_revision_unchanged(self) -> None:
        good = self._sync()
        self.assertEqual(good.status, SyncStatus.SUCCESS, good.errors)
        before = self._articles()

        # A valid edit and a deletion land in the same commit as a file the
        # parser refuses: discovery fails as a whole, so neither the edit nor
        # the deletion is applied, and the source keeps its last good revision.
        edited = _article_markdown().replace("A first paragraph.", "Never applied.")
        self._write("articles/2024-03-07-hello-world.md", edited.encode())
        self._write("articles/2024-03-08-second-post.md", None)
        self._write("articles/notes.md", _article_markdown().encode())
        log = self._sync()

        self.assertEqual(log.status, SyncStatus.PARTIAL)
        self.assertEqual([error["content_type"] for error in log.errors], ["article"])
        self.assertEqual(self._articles(), before)
        self.assertEqual(self.source.last_synced_commit, good.commit_sha)
        self.assertEqual(self.source.last_sync_status, SyncStatus.PARTIAL)

    def test_a_sync_never_deletes_another_sources_rows(self) -> None:
        foreign, _ = upsert_document(
            self.other,
            content_kind="article",
            stable_key="hello-world",
            slug="hello-world",
            title="Foreign",
            summary="Owned by another source.",
            public_path="/fixture-other/hello-world.html",
            source_path="articles/2024-03-07-hello-world.md",
            checksum="0" * 64,
            record={},
        )
        self.assertEqual(self._sync().status, SyncStatus.SUCCESS)
        for relative in self.tree:
            if relative.startswith("articles/"):
                self._write(relative, None)
        log = self._sync()

        self.assertEqual(log.status, SyncStatus.SUCCESS, log.errors)
        self.assertEqual(log.items_deleted, 2)
        self.assertEqual(self._articles(), {})
        self.assertTrue(SyncedDocument.objects.filter(pk=foreign.pk).exists())
        self.assertEqual(get_parser("article").soft_delete_missing(set(), self.other), 0)
        self.assertTrue(SyncedDocument.objects.filter(pk=foreign.pk).exists())


class _RecordingStore(MemoryMediaStore):
    """The offline store, counting uploads and able to refuse them."""

    def __init__(self) -> None:
        super().__init__()
        self.puts: list[str] = []
        self.refuse = False

    def put(self, record, payload: bytes) -> None:
        if self.refuse:
            raise MediaStoreUnavailable("object store upload failed")
        self.puts.append(record["record_key"])
        super().put(record, payload)


class MediaUploadSyncTests(TestCase):
    """A synced media record is only published once its bytes are in the store."""

    COVER = "images/posts/hello-world/cover.png"
    PORTRAIT = "images/authors/alexeygrigorev.jpg"

    def setUp(self) -> None:
        super().setUp()
        SyncedDocument.objects.filter(source__slug__in=("dtc-content", "dtc-main-site")).delete()
        self.store = _RecordingStore()
        patcher = mock.patch("content.sync_parsers.media.media_store", return_value=self.store)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _sync(self, source: ContentSource, repository: Path) -> SyncLog:
        log = sync_content_source(source, repo_dir=repository, force=True)
        source.refresh_from_db()
        return log

    def _media(self, source: ContentSource) -> dict[str, str]:
        rows = SyncedDocument.objects.filter(source=source, content_kind="media")
        return dict(rows.values_list("stable_key", "checksum"))

    def test_a_new_record_uploads_its_bytes_once(self) -> None:
        source = _source("dtc-content")
        payload = _png(b"cover")
        repository = _git_repository({self.COVER: payload})

        log = self._sync(source, repository)
        self.assertEqual(log.status, SyncStatus.SUCCESS, log.errors)
        self.assertEqual(self.store.puts, [self.COVER])
        document = SyncedDocument.objects.get(source=source, stable_key=self.COVER)
        self.assertEqual(document.checksum, hashlib.sha256(payload).hexdigest())
        self.assertEqual(read_media_object(self.store, document.record), payload)

        # A re-sync of the same bytes finds the object and uploads nothing.
        _git_commit(repository)
        log = self._sync(source, repository)
        self.assertEqual(log.status, SyncStatus.SUCCESS, log.errors)
        self.assertEqual(self.store.puts, [self.COVER])

        # Changed bytes are uploaded before the record moves to them.
        changed = _png(b"repainted cover")
        (repository / self.COVER).write_bytes(changed)
        _git_commit(repository)
        log = self._sync(source, repository)
        self.assertEqual(log.status, SyncStatus.SUCCESS, log.errors)
        self.assertEqual(self.store.puts, [self.COVER, self.COVER])
        document.refresh_from_db()
        self.assertEqual(read_media_object(self.store, document.record), changed)

    def test_a_profile_picture_is_uploaded_with_its_record(self) -> None:
        source = _source("dtc-content")
        cover = _png(b"cover")
        payload = _jpeg(b"portrait")
        repository = _git_repository(
            {
                self.COVER: cover,
                "people/alexeygrigorev.md": _person_markdown().encode(),
                self.PORTRAIT: payload,
            }
        )

        log = self._sync(source, repository)
        self.assertEqual(log.status, SyncStatus.SUCCESS, log.errors)
        self.assertEqual(set(self.store.puts), {self.COVER, self.PORTRAIT})
        # Both editorial media and author portraits survive a single dtc-content sync.
        self.assertEqual(set(self._media(source)), {self.COVER, self.PORTRAIT})
        document = SyncedDocument.objects.get(source=source, stable_key=self.PORTRAIT)
        self.assertEqual(read_media_object(self.store, document.record), payload)

    def test_a_failed_upload_publishes_no_record(self) -> None:
        source = _source("dtc-content")
        repository = _git_repository({self.COVER: _png(b"cover")})
        self.store.refuse = True

        log = self._sync(source, repository)
        self.assertEqual(log.status, SyncStatus.PARTIAL)
        self.assertEqual([error["content_type"] for error in log.errors], ["media"])
        self.assertIn("media object upload failed (store-unavailable)", log.errors[0]["error"])
        self.assertIn(self.COVER, log.errors[0]["error"])
        self.assertEqual(self._media(source), {})
        self.assertNotEqual(source.last_synced_commit, log.commit_sha)

    def test_a_failed_upload_leaves_the_existing_record_on_its_old_bytes(self) -> None:
        source = _source("dtc-content")
        original = _png(b"cover")
        repository = _git_repository({self.COVER: original})
        good = self._sync(source, repository)
        self.assertEqual(good.status, SyncStatus.SUCCESS, good.errors)
        before = self._media(source)

        (repository / self.COVER).write_bytes(_png(b"repainted cover"))
        _git_commit(repository)
        self.store.refuse = True
        log = self._sync(source, repository)

        self.assertEqual(log.status, SyncStatus.PARTIAL)
        self.assertEqual(self._media(source), before)
        document = SyncedDocument.objects.get(source=source, stable_key=self.COVER)
        self.assertEqual(read_media_object(self.store, document.record), original)
        self.assertEqual(source.last_synced_commit, good.commit_sha)


class SyncUnderTestSettingsTests(TestCase):
    """A sync in the suite never reaches a real media store, whatever the shell says."""

    def test_an_s3_environment_still_syncs_into_the_offline_store(self) -> None:
        SyncedDocument.objects.filter(source__slug="dtc-content").delete()
        source = _source("dtc-content")
        repository = _git_repository({"images/posts/hello-world/cover.png": _png(b"cover")})
        hostile = {
            "PUBLIC_MEDIA_STORE_BACKEND": "s3",
            "PUBLIC_MEDIA_S3_BUCKET": "dtc-website-media",
            "PUBLIC_MEDIA_S3_REGION": "eu-west-1",
        }
        refuse = AssertionError("the suite built a real media store")
        with (
            mock.patch.dict(os.environ, hostile),
            mock.patch("boto3.client", side_effect=refuse) as client,
            mock.patch.object(S3MediaStore, "__init__", side_effect=refuse) as s3_store,
            mock.patch.object(LocalMediaStore, "__init__", side_effect=refuse) as local_store,
        ):
            self.assertIsInstance(public_media_store(), MemoryMediaStore)
            log = sync_content_source(source, repo_dir=repository, force=True)
        self.assertEqual(log.status, SyncStatus.SUCCESS, log.errors)
        self.assertTrue(SyncedDocument.objects.filter(source=source, content_kind="media").exists())
        client.assert_not_called()
        s3_store.assert_not_called()
        local_store.assert_not_called()


_ARCHIVE_COMMIT = "d" * 40


def _tarball(members: Sequence[tarfile.TarInfo | tuple[str, bytes]]) -> bytes:
    """A GitHub-shaped tarball: one ``owner-repo-sha/`` root above the tree."""

    buffer = io.BytesIO()
    root = f"DataTalksClub-content-{_ARCHIVE_COMMIT[:7]}"
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        directory = tarfile.TarInfo(root)
        directory.type = tarfile.DIRTYPE
        archive.addfile(directory)
        for member in members:
            if isinstance(member, tarfile.TarInfo):
                member.name = f"{root}/{member.name}"
                archive.addfile(member)
                continue
            name, payload = member
            info = tarfile.TarInfo(f"{root}/{name}")
            info.size = len(payload)
            archive.addfile(info, io.BytesIO(payload))
    return buffer.getvalue()


class _FakeResponse:
    def __init__(self, *, payload: bytes = b"", json_body: dict | None = None) -> None:
        self.status_code = 200
        self._payload = payload
        self._json = json_body

    def json(self) -> dict:
        return self._json or {}

    def iter_content(self, chunk_size: int):
        for start in range(0, len(self._payload), chunk_size):
            yield self._payload[start : start + chunk_size]


_REFS_URL = "https://github.com/DataTalksClub/content.git/info/refs?service=git-upload-pack"
_CODELOAD_URL = f"https://codeload.github.com/DataTalksClub/content/tar.gz/{_ARCHIVE_COMMIT}"
_REST_COMMIT_URL = "https://api.github.com/repos/DataTalksClub/content/commits/HEAD"
_REST_TARBALL_URL = f"https://api.github.com/repos/DataTalksClub/content/tarball/{_ARCHIVE_COMMIT}"


class _FakeGitHub:
    """Stands in for ``requests.Session`` on the anonymous public-repository path.

    Anonymous reads stay off the REST API, whose 60/hour per-IP quota every
    container on the production host shares (incident 2026-12-09).
    """

    def __init__(self, tarball: bytes) -> None:
        self.tarball = tarball
        self.paths: list[str] = []

    def __call__(self) -> _FakeGitHub:
        return self

    def request(self, method, url, *, headers, timeout, stream=False):
        del method, timeout, stream
        assert "Authorization" not in headers
        self.paths.append(url)
        if url == _REFS_URL:
            return _FakeResponse(
                payload=(
                    "001e# service=git-upload-pack\n"
                    f"0000015a{_ARCHIVE_COMMIT} HEAD\0symref=HEAD:refs/heads/main\n"
                    f"003f{_ARCHIVE_COMMIT} refs/heads/main\n0000"
                ).encode()
            )
        if url == _CODELOAD_URL:
            return _FakeResponse(payload=self.tarball)
        # community-base <= v0.5.45 read both through the REST API.
        if url == _REST_COMMIT_URL:
            return _FakeResponse(json_body={"sha": _ARCHIVE_COMMIT})
        if url == _REST_TARBALL_URL:
            return _FakeResponse(payload=self.tarball)
        raise AssertionError(f"unexpected GitHub request: {url}")


class GitHubArchiveSyncTests(TestCase):
    """The normal production path: ``sync_content`` without ``--from-disk``.

    The engine resolves the commit from the git ref advertisement and streams
    the codeload tarball, so the container needs no VCS binary and no checkout. The
    archive bound is this site's setting, sized for the image-heavy editorial
    repositories; it still refuses an oversized, traversing or linked archive.
    """

    def setUp(self) -> None:
        super().setUp()
        SyncedDocument.objects.filter(source__slug="dtc-content").delete()
        self.source = _source("dtc-content")

    def _sync(self, tarball: bytes) -> tuple[SyncLog, _FakeGitHub]:
        github = _FakeGitHub(tarball)
        empty_bin = Path(tempfile.mkdtemp(prefix="empty-path-"))
        with (
            mock.patch("community_base.content_sync.github.requests.Session", github),
            # An empty PATH, as in the production container: nothing to shell out to.
            mock.patch.dict(os.environ, {"PATH": str(empty_bin)}),
        ):
            log = sync_content_source(self.source, force=True)
        self.source.refresh_from_db()
        return log, github

    def test_the_site_bound_admits_the_editorial_repositories(self) -> None:
        # Largest measured archive (main-site repo, 2026-11-17): 154,393,811 bytes
        # compressed, 176,214,236 bytes of extracted files. The bound keeps a 2x
        # growth margin over it and stays a hard cap on untrusted input.
        largest_measured = 176_214_236
        bound = settings_module.CONTENT_SYNC_MAX_ARCHIVE_BYTES
        self.assertEqual(bound, 400_000_000)
        self.assertEqual(settings_module.COMMUNITY_BASE["CONTENT_SYNC_MAX_ARCHIVE_BYTES"], bound)
        self.assertEqual(GitHubClient(session=object()).max_archive_bytes, bound)
        self.assertGreaterEqual(bound, 2 * largest_measured)
        self.assertLessEqual(bound, 512 * 1024 * 1024)

    def test_a_normal_sync_reads_the_github_archive_without_a_checkout(self) -> None:
        tarball = _tarball(
            [
                ("articles/2024-03-07-hello-world.md", _article_markdown().encode()),
                ("images/posts/hello-world/cover.png", _png(b"cover")),
            ]
        )
        log, github = self._sync(tarball)

        self.assertEqual(log.status, SyncStatus.SUCCESS, log.errors)
        self.assertEqual(log.commit_sha, _ARCHIVE_COMMIT)
        self.assertEqual(self.source.last_synced_commit, _ARCHIVE_COMMIT)
        self.assertIn(
            github.paths,
            ([_REFS_URL, _CODELOAD_URL], [_REST_COMMIT_URL, _REST_TARBALL_URL]),
        )
        stored = SyncedDocument.objects.get(source=self.source, content_kind="article")
        self.assertEqual(stored.record["provenance"]["revision"], _ARCHIVE_COMMIT)

    def test_an_archive_over_the_bound_is_refused(self) -> None:
        tarball = _tarball([("articles/2024-03-07-hello-world.md", _article_markdown().encode())])
        bounded = {**settings_module.COMMUNITY_BASE, "CONTENT_SYNC_MAX_ARCHIVE_BYTES": 64}
        with self.settings(COMMUNITY_BASE=bounded):
            log, _github = self._sync(tarball)

        self.assertEqual(log.status, SyncStatus.FAILED)
        self.assertIn("exceeds configured size limit", log.errors[0]["error"])
        self.assertFalse(SyncedDocument.objects.filter(source=self.source).exists())
        self.assertFalse(self.source.last_synced_commit)

    def test_traversal_and_content_links_are_refused(self) -> None:
        link = tarfile.TarInfo("articles/2024-03-07-hello-world.md")
        link.type = tarfile.SYMTYPE
        link.linkname = "../../etc/passwd"
        for members, message in (
            ([("../escape.md", b"x")], "unsafe path"),
            ([link], "link or special file"),
        ):
            with self.subTest(message=message):
                log, _github = self._sync(_tarball(members))
                self.assertEqual(log.status, SyncStatus.FAILED)
                self.assertIn(message, log.errors[0]["error"])
                self.assertFalse(SyncedDocument.objects.filter(source=self.source).exists())


class PodwikiRelatedSlugsTests(SimpleTestCase):
    def test_related_names_resolve_to_known_slugs_once_in_order(self) -> None:
        from content.sync_parsers.podwiki import _related_slugs

        titles = {"llms": "llms", "retrieval-augmented generation": "rag", "ai": "ai"}
        self.assertEqual(
            _related_slugs(
                ["Retrieval-Augmented Generation", "AI", "ai", "LLMs", "Nowhere", 7], "llms", titles
            ),
            ["rag", "ai"],
        )
        self.assertEqual(_related_slugs(None, "llms", titles), [])
