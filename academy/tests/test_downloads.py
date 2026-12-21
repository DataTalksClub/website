"""The Academy downloads: the public program PDFs and the syllabus by email.

The program PDF is a public document drawn from the program's own overview
text plus its facts, outcomes, weeks, project, prerequisites and teacher, at
request time.  The full syllabus is drawn by the same code but has no
address: the program page offers a form instead, and a build script writes the
files for the signup backend to mail after a double opt-in.
"""

from __future__ import annotations

import contextlib
import io
import re
from concurrent.futures import ThreadPoolExecutor
from html import unescape
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, cast
from unittest import mock

from community_base.content_sync.checkout import ImmutableCheckout
from community_base.content_sync.parsers import get_parser
from django.test import Client, SimpleTestCase, TestCase, override_settings
from django.utils.html import strip_tags
from reportlab.platypus import Paragraph, Table

from academy import documents, pdf_markdown, presentation
from academy.tests import content as fixture
from content import catalogue
from content.sync_parsers.base import ContentParserError

from .test_academy import ALL_PAGES, OVERVIEW_PDFS, REPOSITORY_ROOT, _clear_academy

PROGRAMS = ("ai-engineering", "agentic-engineering")
#: A PDF's pages, as reportlab writes them: one ``/Type /Page`` object each.
PAGE_OBJECT = re.compile(rb"/Type\s*/Page(?![s])")


def _link_path(program: str, lang: str) -> str:
    """The emailed syllabus link, as the path and query a test client asks for."""

    from urllib.parse import urlsplit

    from academy import signups

    link = urlsplit(signups.syllabus_link(program, lang))
    return f"{link.path}?{link.query}"


def pages_of(body: bytes) -> int:
    return len(PAGE_OBJECT.findall(body))


def words(blocks: list) -> str:
    """What the blocks say, as plain text: paragraphs, and a table cell by cell."""

    held: list[str] = []
    for block in blocks:
        if isinstance(block, Paragraph):
            held.append(unescape(strip_tags(block.text)))
        elif isinstance(block, Table):
            for row in block._cellvalues:  # noqa: SLF001 - the test reads the drawn cells
                for cell in row:
                    if isinstance(cell, Paragraph):
                        held.append(unescape(strip_tags(cell.text)))
    return "\n".join(held)


def source_sentences(markdown: str) -> list[str]:
    """Every heading, paragraph and list item of a Markdown text, as its words."""

    def walk(tokens: list[dict[str, Any]]) -> list[str]:
        held: list[str] = []
        for token in tokens:
            kind = token["type"]
            if kind in {"heading", "paragraph"}:
                held.append(pdf_markdown.plain(token.get("children") or []))
            elif kind == "list":
                for item in token.get("children") or []:
                    held.extend(walk(item.get("children") or []))
            elif token.get("children"):
                held.extend(walk(token["children"]))
        return held

    return walk(cast(list[dict[str, Any]], pdf_markdown._MARKDOWN(markdown)))  # noqa: SLF001 - the site's own parser


def discover(tree: dict[str, bytes]) -> tuple[dict[str, dict], dict]:
    """The program records and the shared copy a content tree publishes."""

    source = type("Source", (), {"slug": "dtc-content"})()
    with ImmutableCheckout(fixture.write_tree(tree), commit_sha="b" * 40) as checkout:
        pages = {
            item.data["record"]["data"]["program"]["slug"]: item.data["record"]
            for item in get_parser("academy_page").discover(checkout, source)
            if item.data["record"]["layout"] == "program"
        }
        shared = get_parser("academy_shared").discover(checkout, source)[0].data["record"]["data"]
    return pages, shared


class ProgramFileTests(SimpleTestCase):
    """A program page's record is built from its page and its own file."""

    def setUp(self) -> None:
        self.pages, self.shared = discover(fixture.academy_tree())
        self.record = self.pages["ai-engineering"]

    def test_the_page_draws_the_english_weeks_of_its_file(self) -> None:
        data = self.record["data"]
        held = fixture.SYLLABUS_FILES["ai-engineering"]
        self.assertEqual(
            data["syllabus"],
            [
                {
                    "title": phase["title"]["en"],
                    "modules": [
                        {
                            "week": module["week"],
                            "title": module["title"]["en"],
                            "produce": module["produce"]["en"],
                        }
                        for module in phase["modules"]
                    ],
                }
                for phase in held["syllabus"]
            ],
        )
        self.assertEqual(data["capstone"]["heading"], "AI Engineering synthetic capstone")
        self.assertEqual(data["capstone"]["modules"][0]["title"], "AI Engineering capstone.")
        # The file as written travels with the record, for the PDFs.
        self.assertEqual(data["syllabus_file"], held)
        self.assertNotIn("capstone", fixture.PAGES["ai-engineering"][0])

    def test_an_edit_to_the_file_alone_changes_the_row(self) -> None:
        """The row's checksum covers both files, so a German-only edit updates it."""

        files = fixture.syllabus_files_copy()
        files["ai-engineering"]["de"]["outcomes"][0] = "Ein anderes Ergebnis."
        pages, _ = discover(fixture.academy_tree(syllabus_files=files))
        self.assertNotEqual(pages["ai-engineering"]["checksum"], self.record["checksum"])
        self.assertEqual(
            pages["agentic-engineering"]["checksum"], self.pages["agentic-engineering"]["checksum"]
        )

    def test_the_programs_are_listed_ai_engineering_first(self) -> None:
        listed = presentation.program_pages(list(self.pages.values()))
        self.assertEqual([page["data"]["program"]["slug"] for page in listed], list(PROGRAMS))

    def test_the_week_count_is_the_last_week_of_the_file(self) -> None:
        self.assertEqual(presentation.weeks_in(self.record), 3)


class OverviewDocumentTests(SimpleTestCase):
    def setUp(self) -> None:
        self.pages, self.shared = discover(fixture.academy_tree())
        self.record = self.pages["ai-engineering"]

    def test_the_overview_is_the_programs_own_text_word_for_word(self) -> None:
        for lang in ("en", "de"):
            with self.subTest(lang=lang):
                text = documents.overview_text(self.record, lang)
                self.assertNotIn("{{ weeks }}", text)
                self.assertIn("3", text)
                drawn = words(documents.overview_blocks(self.record, lang))
                for sentence in source_sentences(text):
                    self.assertIn(sentence, drawn)
                # The overview opening carries no table itself; the public
                # program PDF that follows it lists every week in one.
                self.assertFalse(
                    any(
                        isinstance(block, Table)
                        for block in documents.overview_blocks(self.record, lang)
                    )
                )
                self.assertTrue(
                    any(
                        isinstance(block, Table)
                        for block in documents.program_blocks(self.record, self.shared, lang)
                    )
                )

    def test_the_program_pdf_carries_facts_schedule_curriculum_and_instructor(self) -> None:
        for lang in ("en", "de"):
            with self.subTest(lang=lang):
                blocks = documents.program_blocks(self.record, self.shared, lang)
                opening = words(blocks[: len(documents.overview_blocks(self.record, lang))])
                self.assertIn("AI Engineering", opening)
                drawn = words(blocks)
                for text in (
                    self.shared["syllabus_pdf"]["facts"][lang],
                    self.shared["syllabus_pdf"]["hours"][lang],
                    self.shared["syllabus_pdf"]["funding"][lang],
                    self.shared["syllabus_pdf"]["weeks_heading"][lang],
                    self.shared["syllabus_pdf"]["teacher"][lang],
                    "https://datatalks.club/academy/ai-engineering/",
                ):
                    self.assertIn(text, drawn)
                tables = [block for block in blocks if isinstance(block, Table)]
                weeks = [row[0] for table in tables for row in table._cellvalues[1:]]  # noqa: SLF001 - the test reads the drawn cells
                drawn_weeks = [unescape(strip_tags(cell.text)) for cell in weeks]
                self.assertEqual(drawn_weeks, ["1", "2", "2", "3"])

    def test_the_mailed_syllabus_keeps_its_cover(self) -> None:
        for lang in ("en", "de"):
            with self.subTest(lang=lang):
                mailed = words(documents.syllabus_blocks(self.record, self.shared, lang))
                program = words(documents.program_blocks(self.record, self.shared, lang))
                # The mailed file keeps its own cover; the public program PDF
                # opens with the overview text instead and never repeats it.
                self.assertIn(self.shared["syllabus_pdf"]["cover"][lang], mailed)
                self.assertNotIn(self.shared["syllabus_pdf"]["cover"][lang], program)
                for text in (
                    self.shared["syllabus_pdf"]["facts"][lang],
                    self.shared["syllabus_pdf"]["funding"][lang],
                ):
                    self.assertIn(text, mailed)
                    self.assertIn(text, program)

    def test_the_standing_date_opens_the_document(self) -> None:
        paragraphs = [
            block
            for block in documents.overview_blocks(self.record, "en")
            if isinstance(block, Paragraph)
        ]
        self.assertEqual(unescape(strip_tags(paragraphs[0].text)), "AI Engineering")
        self.assertEqual(paragraphs[0].style.name, "title")
        self.assertTrue(paragraphs[1].text.startswith("Last updated"))
        self.assertEqual(paragraphs[1].style.name, "meta")

    def test_the_drawn_file_is_one_to_two_pages_and_deterministic(self) -> None:
        for record in self.pages.values():
            for lang in ("en", "de"):
                with self.subTest(program=record["data"]["program"]["slug"], lang=lang):
                    body = documents.overview(record, self.shared, lang)
                    self.assertTrue(body.startswith(b"%PDF"))
                    self.assertGreaterEqual(pages_of(body), 1)
                    self.assertLessEqual(pages_of(body), 2)
                    self.assertEqual(body, documents.overview(record, self.shared, lang))

    def test_long_dates_read_as_each_language_writes_them(self) -> None:
        self.assertEqual(documents.long_date("2026-11-28", "en"), "28 November 2026")
        self.assertEqual(documents.long_date("2026-03-01", "de"), "1. März 2026")


class SyllabusDocumentTests(SimpleTestCase):
    def setUp(self) -> None:
        self.pages, self.shared = discover(fixture.academy_tree())
        self.record = self.pages["ai-engineering"]

    def test_the_english_syllabus_reads_the_page(self) -> None:
        data = self.record["data"]
        held = fixture.SYLLABUS_FILES["ai-engineering"]
        drawn = words(documents.syllabus_blocks(self.record, self.shared, "en"))
        for text in (
            data["hero"]["lead"],
            data["outcomes"]["items"][0],
            data["prerequisites"],
            data["project"],
            data["capstone"]["heading"],
            data["capstone"]["modules"][0]["title"],
            self.shared["syllabus_pdf"]["facts"]["en"],
            self.shared["syllabus_pdf"]["funding"]["en"],
            held["syllabus"][0]["title"]["en"],
            held["syllabus"][0]["modules"][0]["produce"]["en"],
            "https://datatalks.club/academy/ai-engineering/",
        ):
            self.assertIn(text, drawn)

    def test_the_german_syllabus_reads_the_file(self) -> None:
        held = fixture.SYLLABUS_FILES["ai-engineering"]
        drawn = words(documents.syllabus_blocks(self.record, self.shared, "de"))
        for text in (
            held["de"]["title"],
            held["de"]["intro"],
            held["de"]["outcomes"][4],
            held["de"]["prerequisites"],
            held["de"]["project"],
            held["capstone"]["heading"]["de"],
            held["syllabus"][1]["modules"][0]["title"]["de"],
            held["syllabus"][1]["modules"][0]["produce"]["de"],
            self.shared["syllabus_pdf"]["weeks_heading"]["de"],
            self.shared["syllabus_pdf"]["table"]["result"]["de"],
        ):
            self.assertIn(text, drawn)
        self.assertNotIn(held["syllabus"][1]["modules"][0]["title"]["en"], drawn)

    def test_every_week_of_the_file_is_in_the_table(self) -> None:
        for lang in ("en", "de"):
            with self.subTest(lang=lang):
                tables = [
                    b
                    for b in documents.syllabus_blocks(self.record, self.shared, lang)
                    if isinstance(b, Table)
                ]
                weeks = [row[0] for table in tables for row in table._cellvalues[1:]]  # noqa: SLF001
                drawn = [unescape(strip_tags(cell.text)) for cell in weeks]
                self.assertEqual(drawn, ["1", "2", "2", "3"])

    def test_the_standing_line_names_the_date_the_version_and_the_page(self) -> None:
        line = documents.standing(self.record, self.shared, "en")
        self.assertEqual(
            line,
            "Synthetic footer 28 November 2026 "
            + self.record["checksum"][:8]
            + " https://datatalks.club/academy/ai-engineering/",
        )
        self.assertIn("28. November 2026", documents.standing(self.record, self.shared, "de"))

    def test_the_file_opens_on_the_facts(self) -> None:
        blocks = documents.syllabus_blocks(self.record, self.shared, "en")
        opening = words(blocks[:9])
        self.assertIn("AI Engineering", opening)
        self.assertIn(self.shared["syllabus_pdf"]["facts"]["en"], opening)
        self.assertIn(self.shared["syllabus_pdf"]["funding"]["en"], opening)

    def test_the_drawn_file_is_a_pdf_in_its_own_language(self) -> None:
        for lang in ("en", "de"):
            body = documents.syllabus(self.record, self.shared, lang)
            self.assertTrue(body.startswith(b"%PDF"))
            self.assertIn(f"/Lang ({lang})".encode(), body)


class OverviewPdfViewTests(TestCase):
    def setUp(self) -> None:
        _clear_academy()
        fixture.publish()

    def test_every_program_serves_its_overview_in_both_languages(self) -> None:
        for path in OVERVIEW_PDFS:
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response["Content-Type"], "application/pdf")
                self.assertTrue(response.content.startswith(b"%PDF"))
                self.assertGreaterEqual(pages_of(response.content), 1)
                self.assertLessEqual(pages_of(response.content), 2)
                self.assertIn("inline", response["Content-Disposition"])
                self.assertIn("overview", response["Content-Disposition"])
                # A registered public route: its own cache directive stands.
                self.assertEqual(response["Cache-Control"], "public, max-age=300")
                self.assertEqual(response["X-Content-Type-Options"], "nosniff")

    def test_each_overview_names_its_own_canonical_in_a_link_header(self) -> None:
        for path in OVERVIEW_PDFS:
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(
                    response["Link"], f'<https://datatalks.club{path}>; rel="canonical"'
                )

    def test_the_file_is_rebuilt_only_when_the_program_changes(self) -> None:
        first = self.client.get("/academy/ai-engineering/overview.pdf")
        self.assertEqual(first.status_code, 200)
        again = self.client.get(
            "/academy/ai-engineering/overview.pdf", HTTP_IF_NONE_MATCH=first["ETag"]
        )
        self.assertEqual(again.status_code, 304)
        self.assertEqual(again.content, b"")

    def test_the_syllabus_has_no_public_address(self) -> None:
        for path in (
            "/academy/ai-engineering/syllabus.pdf",
            "/academy/ai-engineering/syllabus-de.pdf",
            "/academy/agentic-engineering/syllabus.pdf",
            "/academy/agentic-engineering/syllabus-de.pdf",
            "/academy/ai-engineering/overview-fr.pdf",
            "/academy/faq/overview.pdf",
            "/academy/ai-engineering/overview.pdf/",
        ):
            with self.subTest(path=path):
                self.assertEqual(self.client.get(path).status_code, 404)

    def test_nothing_links_to_a_syllabus_file(self) -> None:
        sitemap = self.client.get("/academy/sitemap.xml").content.decode()
        for path in (*ALL_PAGES, "/academy/sitemap.xml"):
            with self.subTest(path=path):
                body = self.client.get(path).content.decode()
                self.assertNotIn("syllabus.pdf", body)
                self.assertNotIn("syllabus-de.pdf", body)
        self.assertNotIn("syllabus", sitemap)

    def test_an_empty_database_answers_404(self) -> None:
        _clear_academy()
        for path in OVERVIEW_PDFS:
            with self.subTest(path=path):
                self.assertEqual(self.client.get(path).status_code, 404)

    def test_concurrent_overview_pdf_renders_do_not_race_on_fonts(self) -> None:
        pages, shared = discover(fixture.academy_tree())
        jobs = [
            (pages[program], lang)
            for _ in range(4)
            for program in PROGRAMS
            for lang in ("en", "de")
        ]
        with ThreadPoolExecutor(max_workers=8) as pool:
            pdfs = list(pool.map(lambda job: documents.overview(job[0], shared, job[1]), jobs))
        self.assertEqual(len(pdfs), len(jobs))
        for body in pdfs:
            self.assertTrue(body.startswith(b"%PDF"))

    @override_settings(
        ALLOWED_HOSTS=["datatalks.club"],
        NOINDEX=True,
        APEX_CUTOVER_ENABLED=True,
    )
    def test_apex_overview_pdfs_and_500_omit_noindex(self) -> None:
        from academy import views as academy_views

        for path in OVERVIEW_PDFS:
            with self.subTest(path=path):
                response = self.client.get(path, HTTP_HOST="datatalks.club", secure=True)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(
                    response["Link"], f'<https://datatalks.club{path}>; rel="canonical"'
                )
                self.assertNotIn("X-Robots-Tag", response)
                directives = [d.strip() for d in response["Cache-Control"].split(",")]
                for directive in (
                    "public",
                    "max-age=300",
                    "s-maxage=3600",
                    "stale-while-revalidate=82800",
                    "stale-if-error=86400",
                ):
                    self.assertIn(directive, directives)
                self.assertNotIn("Cookie", response.get("Vary", ""))

        session_pdf = self.client.get(
            "/academy/ai-engineering/overview.pdf",
            HTTP_HOST="datatalks.club",
            secure=True,
            HTTP_COOKIE="sessionid=opaque",
        )
        self.assertEqual(session_pdf.status_code, 200)
        self.assertEqual(session_pdf["Cache-Control"], "private, no-store, max-age=0")

        academy_views._clear_overview_cache()
        client = Client(raise_request_exception=False)
        with mock.patch.object(documents, "overview", side_effect=RuntimeError("boom")):
            error = client.get(
                "/academy/ai-engineering/overview.pdf",
                HTTP_HOST="datatalks.club",
                secure=True,
            )
        self.assertEqual(error.status_code, 500)
        self.assertNotIn("X-Robots-Tag", error)


class SuppliedFileTests(TestCase):
    """A finished PDF in the content repository replaces the drawn one."""

    FILE = b"%PDF-1.7\n% a finished Academy document\n%%EOF\n"

    def publish(self, *names: str) -> None:
        from academy import views as academy_views

        tree = fixture.academy_tree()
        for name in names:
            tree[f"images/academy/documents/{name}"] = self.FILE
        _clear_academy()
        fixture.publish(tree)
        academy_views._clear_overview_cache()

    def test_nothing_supplied_draws_both_files(self) -> None:
        from academy import supplied

        self.publish()
        self.assertIsNone(supplied.pdf("ai-engineering", supplied.SYLLABUS, "en"))
        self.assertIsNone(supplied.pdf("ai-engineering", supplied.OVERVIEW, "en"))
        drawn = self.client.get("/academy/ai-engineering/overview.pdf")
        self.assertEqual(drawn.status_code, 200)
        self.assertNotEqual(drawn.content, self.FILE)

    def test_a_supplied_syllabus_is_the_emailed_file_in_its_language_only(self) -> None:
        from academy import supplied

        self.publish("ai-engineering-syllabus-en.pdf")
        self.assertEqual(supplied.pdf("ai-engineering", supplied.SYLLABUS, "en"), self.FILE)
        self.assertIsNone(supplied.pdf("ai-engineering", supplied.SYLLABUS, "de"))
        self.assertIsNone(supplied.pdf("agentic-engineering", supplied.SYLLABUS, "en"))
        english = self.client.get(_link_path("ai-engineering", "en"))
        self.assertEqual(english.status_code, 200)
        self.assertEqual(english.content, self.FILE)
        self.assertEqual(english["X-Robots-Tag"], "noindex, nofollow")
        german = self.client.get(_link_path("ai-engineering", "de"))
        self.assertEqual(german.status_code, 200)
        self.assertTrue(german.content.startswith(b"%PDF"))
        self.assertNotEqual(german.content, self.FILE)
        # No page names the file, and the public overview is still drawn.
        body = self.client.get("/academy/ai-engineering/").content.decode()
        self.assertNotIn("ai-engineering-syllabus-en.pdf", body)
        self.assertNotEqual(
            self.client.get("/academy/ai-engineering/overview.pdf").content, self.FILE
        )

    def test_a_supplied_overview_is_the_public_file(self) -> None:
        self.publish("ai-engineering-overview-en.pdf")
        response = self.client.get("/academy/ai-engineering/overview.pdf")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, self.FILE)
        self.assertEqual(response["Content-Type"], "application/pdf")
        german = self.client.get("/academy/ai-engineering/overview-de.pdf")
        self.assertNotEqual(german.content, self.FILE)


class DownloadLinkTests(TestCase):
    def setUp(self) -> None:
        _clear_academy()
        fixture.publish()
        self.shared = catalogue.academy_shared()["data"]

    def test_each_program_page_links_both_overviews_and_offers_the_form(self) -> None:
        label = self.shared["downloads"]["overview"]["label"]["en"]
        for slug in PROGRAMS:
            with self.subTest(program=slug):
                body = self.client.get(f"/academy/{slug}/").content.decode()
                self.assertEqual(body.count(f">{label}<"), 1)
                self.assertIn(f'href="/academy/{slug}/overview.pdf"', body)
                self.assertIn(
                    f'href="/academy/{slug}/overview-de.pdf" hreflang="de" lang="de"', body
                )
                self.assertIn('<span class="academy-link-note">Deutsch</span>', body)
                # The weeks stay in the page, and the downloads close their chapter.
                self.assertLess(body.index('id="syllabus-heading"'), body.index('id="downloads"'))
                self.assertLess(body.index('id="downloads"'), body.index('id="project-heading"'))
                form = body[body.index("data-academy-syllabus") :]
                form = form[: form.index("</form>")]
                self.assertIn(f'data-source="syllabus-{slug}"', body)
                self.assertIn('type="radio" name="lang" value="en" checked>', form)
                self.assertIn('type="radio" name="lang" value="de">', form)
                self.assertIn('type="email" name="email" required', form)
                # The questionnaire: the name, then one required select per question.
                copy = self.shared["downloads"]["syllabus_form"]["en"]
                self.assertIn('type="text" name="name" required', form)
                self.assertIn(copy["name_label"], form)
                for question in copy["questions"]:
                    key = question["key"]
                    self.assertIn(f'name="{key}" required data-answer="{key}"', form)
                    self.assertIn(question["label"], form)
                    self.assertIn(question["error"], form)
                    for option in question["options"]:
                        self.assertIn(f'<option value="{option["value"]}">', form)
                self.assertLess(form.index('name="name"'), form.index('name="email"'))
                self.assertLess(
                    form.index('name="email"'), form.index('name="programming_experience"')
                )
                self.assertLess(
                    form.index('name="programming_experience"'),
                    form.index('name="work_situation"'),
                )
                self.assertIn(self.shared["downloads"]["syllabus_form"]["en"]["button"], form)
                self.assertIn('href="/academy/privacy/"', form)
                self.assertIn(self.shared["downloads"]["syllabus_form"]["en"]["micro"], form)
                # The page's copy names the backend only for the confirm link.
                self.assertEqual(body.count("data-academy-syllabus"), 1)

    def test_the_german_guide_offers_both_programs_ai_engineering_first(self) -> None:
        copy = self.shared["downloads"]["syllabus_form"]["de"]
        body = self.client.get("/academy/bildungsgutschein/").content.decode()
        self.assertEqual(body.count("Synthetischer Überblick (PDF)"), 2)
        self.assertLess(
            body.index('href="/academy/ai-engineering/overview-de.pdf"'),
            body.index('href="/academy/agentic-engineering/overview-de.pdf"'),
        )
        self.assertLess(
            body.index('data-source="syllabus-ai-engineering"'),
            body.index('data-source="syllabus-agentic-engineering"'),
        )
        for text in (
            copy["heading"],
            copy["text"],
            copy["button"],
            copy["micro"],
            "AI Engineering",
            "Agentic Engineering",
        ):
            self.assertIn(text, body)
        self.assertEqual(body.count("data-academy-syllabus"), 2)
        self.assertNotIn(self.shared["downloads"]["syllabus_form"]["en"]["button"], body)

    def test_the_guide_offers_the_copy_of_its_own_language(self) -> None:
        pages = fixture.pages_copy()
        pages["bildungsgutschein"][0]["lang"] = "en"
        _clear_academy()
        fixture.publish(fixture.academy_tree(pages=pages))
        body = self.client.get("/academy/bildungsgutschein/").content.decode()
        self.assertEqual(body.count("data-academy-syllabus"), 2)
        self.assertEqual(body.count("Synthetic overview (PDF)"), 2)
        self.assertNotIn("Synthetischer Überblick (PDF)", body)
        self.assertNotIn(self.shared["downloads"]["syllabus_form"]["de"]["button"], body)

    def test_a_page_without_copy_in_its_language_links_no_form(self) -> None:
        pages = fixture.pages_copy()
        pages["bildungsgutschein"][0]["lang"] = "fr"
        _clear_academy()
        with self.assertRaises(ContentParserError):
            fixture.publish(fixture.academy_tree(pages=pages))

    def test_structured_data_names_the_overviews_and_no_syllabus(self) -> None:
        body = self.client.get("/academy/ai-engineering/").content.decode()
        held = "\n".join(re.findall(r'application/ld\+json">(.*?)</script>', body, re.S))
        self.assertIn('"associatedMedia":[', held)
        self.assertIn("https://datatalks.club/academy/ai-engineering/overview-de.pdf", held)
        self.assertNotIn("syllabus", held)


class BuildScriptTests(SimpleTestCase):
    def test_the_script_writes_four_files_outside_the_repository(self) -> None:
        from scripts import build_academy_syllabus_pdfs as build

        root = fixture.git_repository(fixture.academy_tree())
        with TemporaryDirectory() as out, mock.patch.object(build, "ROOT", root):
            self.assertEqual(build.main(["--content", str(root), "--out", out]), 0)
            written = sorted(path.name for path in Path(out).iterdir())
        self.assertEqual(
            written,
            [
                "agentic-engineering-de.pdf",
                "agentic-engineering-en.pdf",
                "ai-engineering-de.pdf",
                "ai-engineering-en.pdf",
            ],
        )

    def test_the_script_refuses_to_write_inside_the_repository(self) -> None:
        from scripts import build_academy_syllabus_pdfs as build

        root = fixture.git_repository(fixture.academy_tree())
        with TemporaryDirectory(dir=REPOSITORY_ROOT) as inside:
            with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                build.main(["--content", str(root), "--out", inside])
            self.assertEqual(list(Path(inside).iterdir()), [])

    def test_the_script_refuses_a_checkout_without_the_programs(self) -> None:
        from scripts import build_academy_syllabus_pdfs as build

        root = fixture.git_repository(fixture.academy_tree(syllabus_files={}))
        with TemporaryDirectory() as out, self.assertRaises(ContentParserError):
            build.build(root, Path(out))


class ParserRefusalTests(SimpleTestCase):
    def test_a_program_page_without_its_file_is_refused(self) -> None:
        source = type("Source", (), {"slug": "dtc-content"})()
        tree = fixture.academy_tree(syllabus_files={})
        with ImmutableCheckout(fixture.write_tree(tree), commit_sha="b" * 40) as checkout:
            with self.assertRaises(ContentParserError) as refusal:
                get_parser("academy_page").discover(checkout, source)
        self.assertIn("has no syllabus file", str(refusal.exception))
