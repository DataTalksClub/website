"""Printable download worksheets: synced from ``downloads/<slug>.yaml``, drawn as PDFs."""

from __future__ import annotations

import re
from html import unescape

import yaml
from community_base.content_sync.checkout import ImmutableCheckout
from community_base.content_sync.media import media_store
from community_base.content_sync.parsers import get_parser
from django.test import TestCase, override_settings
from django.utils.html import strip_tags
from reportlab.platypus import KeepTogether, Paragraph, Table

from content import download_documents
from content.models import SyncedDocument
from content.projection_helpers import ProjectionBuildError
from content.sync_parsers.base import ContentParserError

from .test_sync_parsers import _source, _write_tree

REJECTED = (ContentParserError, ProjectionBuildError)
PAGE_OBJECT = re.compile(rb"/Type\s*/Page(?![s])")


def _words(blocks) -> str:
    """What the blocks say, as plain text."""

    held: list[str] = []
    for block in blocks:
        if isinstance(block, Paragraph):
            held.append(unescape(strip_tags(block.text)))
        elif isinstance(block, Table):
            for row in block._cellvalues:
                for cell in row:
                    held.append(_words(cell if isinstance(cell, list) else [cell]))
        elif isinstance(block, KeepTogether):
            held.append(_words(block._content))
    return " ".join(held)


def _module(number: int) -> dict:
    return {
        "title": f"Module title {number}",
        "focus": f"What module {number} is for.",
        "checks": [f"Check {number}.{index}" for index in (1, 2, 3)],
        "task": f"The mini task of module {number}.",
    }


def _worksheet(**changes) -> dict:
    data = {
        "eyebrow": "DataTalks.Club · Synthetic",
        "title": "Synthetic Roadmap Tracker",
        "lead": "A synthetic lead.",
        "how_to": ["Step one.", "Step two.", "Step three."],
        "modules": [_module(number) for number in range(1, 7)],
        "closing": "A synthetic closing line.",
        "links": [
            {"label": "Roadmap", "url": "https://datatalks.club/wiki/data-engineer-roadmap"},
            {
                "label": "Courses",
                "url": "https://datatalks.club/blog/free-data-engineering-courses.html",
            },
        ],
    }
    data.update(changes)
    return data


def _yaml(data: dict) -> bytes:
    return yaml.safe_dump(data, allow_unicode=True, sort_keys=False).encode()


class DownloadWorksheetParserTests(TestCase):
    def setUp(self) -> None:
        super().setUp()
        SyncedDocument.objects.filter(content_kind="download_worksheet").delete()
        self.source = _source("dtc-content")
        self.parser = get_parser("download_worksheet")

    def checkout(self, tree: dict[str, bytes]) -> ImmutableCheckout:
        return ImmutableCheckout(_write_tree(tree), commit_sha="a" * 40)

    def test_registered(self) -> None:
        self.assertEqual(type(self.parser).__name__, "DownloadWorksheetParser")

    def test_discover_upsert_and_delete(self) -> None:
        tree = {"downloads/synthetic-tracker.yaml": _yaml(_worksheet())}
        with self.checkout(tree) as checkout:
            items = self.parser.discover(checkout, self.source)
            self.assertEqual([item.key for item in items], ["synthetic-tracker"])
            record = items[0].data["record"]
            self.assertEqual(record["public_path"], "/resources/synthetic-tracker")
            self.assertEqual(len(record["modules"]), 6)
            self.assertEqual(record["modules"][0]["checks"][0], "Check 1.1")
            self.assertEqual(
                record["provenance"]["source_path"], "downloads/synthetic-tracker.yaml"
            )
            result = self.parser.upsert(items[0], self.source, media_store())
        self.assertEqual(result.action, "created")
        stored = SyncedDocument.objects.get(content_kind="download_worksheet")
        self.assertEqual(
            (stored.stable_key, stored.slug), ("synthetic-tracker", "synthetic-tracker")
        )
        self.assertEqual(self.parser.soft_delete_missing(set(), self.source), 1)

    def test_a_repository_without_downloads_publishes_nothing(self) -> None:
        with self.checkout({"slack.yaml": b"title: x\n"}) as checkout:
            self.assertEqual(self.parser.discover(checkout, self.source), [])

    def test_other_sources_are_ignored(self) -> None:
        tree = {"downloads/synthetic-tracker.yaml": _yaml(_worksheet())}
        with self.checkout(tree) as checkout:
            self.assertEqual(self.parser.discover(checkout, _source("dtc-podwiki-x")), [])

    def test_course_slug_is_optional_and_checked(self) -> None:
        for given, expected in ((None, ""), ("de-zoomcamp", "de-zoomcamp")):
            data = _worksheet() if given is None else _worksheet(course_slug=given)
            tree = {"downloads/synthetic-tracker.yaml": _yaml(data)}
            with self.subTest(given), self.checkout(tree) as checkout:
                record = self.parser.discover(checkout, self.source)[0].data["record"]
                self.assertEqual(record["course_slug"], expected)
        for bad in ("", "DE-Zoomcamp", "de zoomcamp", "../x", None, 7, ["de-zoomcamp"], "a" * 81):
            tree = {"downloads/tracker.yaml": _yaml(_worksheet(course_slug=bad))}
            with self.subTest(bad=bad), self.checkout(tree) as checkout:
                with self.assertRaises(REJECTED):
                    self.parser.discover(checkout, self.source)

    def test_the_eyebrow_is_optional_and_never_drawn(self) -> None:
        without = {k: v for k, v in _worksheet().items() if k != "eyebrow"}
        for data, expected in ((without, ""), (_worksheet(), "DataTalks.Club · Synthetic")):
            tree = {"downloads/tracker.yaml": _yaml(data)}
            with self.subTest(expected), self.checkout(tree) as checkout:
                record = self.parser.discover(checkout, self.source)[0].data["record"]
            self.assertEqual(record["eyebrow"], expected)
            drawn = _words(download_documents.blocks(record))
            self.assertNotIn("DataTalks.Club · Synthetic", drawn)
            self.assertNotIn("DATATALKS.CLUB", drawn)
            self.assertIn("How to use this tracker", drawn)

    def test_malformed_worksheets_are_rejected(self) -> None:
        cases = {
            "unknown field": _yaml(_worksheet(extra="x")),
            "missing field": _yaml({k: v for k, v in _worksheet().items() if k != "closing"}),
            "plain http link": _yaml(_worksheet(links=[{"label": "x", "url": "http://x.test/"}])),
            "too many modules": _yaml(_worksheet(modules=[_module(n) for n in range(1, 18)])),
            "no checks": _yaml(_worksheet(modules=[{**_module(1), "checks": []}])),
            "empty task": _yaml(_worksheet(modules=[{**_module(1), "task": " "}])),
            "plain http learn link": _yaml(
                _worksheet(
                    modules=[{**_module(1), "learn": {"label": "x", "url": "http://x.test/"}}]
                )
            ),
        }
        for name, body in cases.items():
            with self.subTest(name), self.checkout({"downloads/tracker.yaml": body}) as checkout:
                with self.assertRaises(REJECTED):
                    self.parser.discover(checkout, self.source)

    def test_a_module_may_name_where_to_learn_it(self) -> None:
        learn = {"label": "Lesson one", "url": "https://example.test/lesson-1"}
        modules = [{**_module(1), "learn": learn}, _module(2)]
        tree = {"downloads/tracker.yaml": _yaml(_worksheet(modules=modules))}
        with self.checkout(tree) as checkout:
            record = self.parser.discover(checkout, self.source)[0].data["record"]
        self.assertEqual(record["modules"][0]["learn"], learn)
        self.assertIsNone(record["modules"][1]["learn"])
        drawn = _words(download_documents.blocks(record))
        self.assertIn("Learn it:", drawn)
        self.assertIn("Lesson one", drawn)

    def test_bad_paths_are_rejected(self) -> None:
        for path in (
            "downloads/Tracker.yaml",
            "downloads/nested/tracker.yaml",
            "downloads/tracker.yml",
        ):
            with self.subTest(path), self.checkout({path: _yaml(_worksheet())}) as checkout:
                with self.assertRaises(REJECTED):
                    self.parser.discover(checkout, self.source)


@override_settings(DOWNLOADS_CATALOG_ENABLED=False, DOWNLOADS_GATE_LEGACY_PDF=False)
class WorksheetPdfRouteTests(TestCase):
    def setUp(self) -> None:
        super().setUp()
        SyncedDocument.objects.filter(content_kind="download_worksheet").delete()
        source = _source("dtc-content")
        parser = get_parser("download_worksheet")
        tree = {"downloads/synthetic-tracker.yaml": _yaml(_worksheet())}
        with ImmutableCheckout(_write_tree(tree), commit_sha="b" * 40) as checkout:
            for item in parser.discover(checkout, source):
                parser.upsert(item, source, media_store())

    def test_pdf_is_a_two_page_download_carrying_the_record(self) -> None:
        response = self.client.get("/resources/synthetic-tracker.pdf")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/pdf")
        self.assertEqual(
            response["Content-Disposition"], 'attachment; filename="synthetic-tracker.pdf"'
        )
        self.assertEqual(
            response["Link"],
            '<https://datatalks.club/resources/synthetic-tracker.pdf>; rel="canonical"',
        )
        self.assertEqual(response["X-Content-Type-Options"], "nosniff")
        self.assertIn("public", response["Cache-Control"])
        self.assertFalse(response.cookies)
        self.assertEqual(len(PAGE_OBJECT.findall(response.content)), 2)
        self.assertIn(b"/URI (https://datatalks.club/wiki/data-engineer-roadmap)", response.content)
        self.assertIn(
            b"/URI (https://datatalks.club/blog/free-data-engineering-courses.html)",
            response.content,
        )

    def test_the_blocks_carry_every_module_check_and_task(self) -> None:
        record = SyncedDocument.objects.get(content_kind="download_worksheet").record
        drawn = _words(download_documents.blocks(record))
        for expected in (
            "Synthetic Roadmap Tracker",
            "A synthetic lead.",
            "Step three.",
            "A synthetic closing line.",
            "Mini task:",
        ):
            self.assertIn(expected, drawn)
        for number in range(1, 7):
            module = _module(number)
            for text in (module["title"], module["focus"], module["task"], *module["checks"]):
                self.assertIn(text, drawn)

    def test_the_same_record_draws_the_same_bytes(self) -> None:
        first = self.client.get("/resources/synthetic-tracker.pdf")
        second = self.client.get("/resources/synthetic-tracker.pdf")
        self.assertEqual(first.content, second.content)
        self.assertEqual(first["ETag"], second["ETag"])

    def test_unknown_slug_and_unsafe_methods(self) -> None:
        self.assertEqual(self.client.get("/resources/no-such-sheet.pdf").status_code, 404)
        self.assertEqual(self.client.post("/resources/synthetic-tracker.pdf").status_code, 405)

    def test_withdrawn_row_is_gone(self) -> None:
        SyncedDocument.objects.filter(content_kind="download_worksheet").delete()
        self.assertEqual(self.client.get("/resources/synthetic-tracker.pdf").status_code, 404)
