"""The Academy AI Engineering 2027 inline link: no top strip, quiet inline sentence on 8 pages.

The top announcement strip (previously ``templates/core/_academy_banner.html``)
was removed everywhere so the site does not center on the Academy.  Only the
eight remaining pages from the 2026-12-06 internal-link expansion (plus the
slashless ``/docs/general`` alias) carry an ordinary inline sentence with a
link to ``/academy/ai-engineering/`` and the preserved ``utm_content`` value.
Podcast pages never carry the note.
"""

from __future__ import annotations

import html
import re
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urljoin, urlsplit

from django.template.loader import render_to_string
from django.test import RequestFactory, SimpleTestCase, TestCase

from content import catalogue
from core.academy_banner import (
    ACADEMY_INLINE_LINK_PATHS,
    academy_inline_utm_content,
)
from core.site_settings import (
    ANNOUNCEMENT_ENABLED_KEY,
    ANNOUNCEMENT_MESSAGE_KEY,
    update_site_settings,
)

EXPANSION_TABLE = {
    "/books/a-visual-introduction-to-deep-learning.html": "a-visual-introduction-to-deep-learning",
    "/books/grokking-machine-learning.html": "grokking-machine-learning",
    "/books/interpretable-machine-learning-with-python.html": (
        "interpretable-machine-learning-with-python"
    ),
    "/books/grokking-deep-reinforcement-learning.html": "grokking-deep-reinforcement-learning",
    "/books/ai-and-machine-learning-for-coders.html": "ai-and-machine-learning-for-coders",
    "/blog/8-newsletters-for-data-science-ai-and-ml-enthusiasts.html": (
        "8-newsletters-for-data-science-ai-and-ml-enthusiasts"
    ),
    "/wiki": "wiki",
    "/docs/general/": "docs-general",
    "/docs/general": "docs-general",
}

OFF_PATHS = (
    "/",
    "/academy",
    "/academy/",
    "/academy/ai-engineering/",
    "/academy/bildungsgutschein/",
    "/blog/data-engineering-zoomcamp.html",
    "/blog/mlops-zoomcamp.html",
    "/blog/slack-communities.html",
    "/books/llm-engineer-s-handbook.html",
    "/people/alexey-grigorev/",
    "/people/alexey-grigorev",
    "/accounts/login/",
    "/accounts/signup/",
    "/studio/",
    "/api/v1/admin/settings",
    "/admin/",
    "/slack",
    "/courses",
    "/courses/ml-zoomcamp/",
    "/docs/courses/data-engineering-zoomcamp/",
    "/docs/courses/zoomcamp-logistics/",
    "/courses/de-zoomcamp/faq",
    "/events",
    "/events/",
    "/events/past",
    "/wiki/",
    "/podcast",
    "/podcast/",
    "/podcast/s07/e05-machine-learning-system-design-interview",
    "/podcast/s04/e01-from-software-engineer-to-machine-learning",
    "/docs/general/more",
    "/terms",
    "/blog/",
)

INLINE_NOTE = re.compile(
    r'<p class="academy-inline-note"[^>]*>(?P<inner>.*?)</p>',
    re.S,
)
LINK = re.compile(r"<a\b(?P<attributes>[^>]*)>(?P<label>.*?)</a>", re.S)


def inline_href(utm_content: str) -> str:
    """The link as the browser reads it: the ampersands Django escaped, decoded."""

    return (
        "/academy/ai-engineering/?utm_source=datatalks.club&utm_medium=banner"
        f"&utm_campaign=academy-ai-eng-2027&utm_content={utm_content}"
    )


def link_href(inner: str) -> str:
    link = LINK.search(inner)
    assert link is not None, inner
    href = re.search(r'href="([^"]+)"', link.group("attributes"))
    assert href is not None, link.group("attributes")
    return html.unescape(href.group(1))


class AcademyInlineAllowlistTests(SimpleTestCase):
    def test_the_allowlist_is_the_expansion_table(self) -> None:
        self.assertEqual(ACADEMY_INLINE_LINK_PATHS, EXPANSION_TABLE)

    def test_every_allowlisted_path_answers_its_own_utm_content(self) -> None:
        for path, utm_content in EXPANSION_TABLE.items():
            with self.subTest(path=path):
                self.assertEqual(academy_inline_utm_content(path), utm_content)

    def test_nothing_else_shows_the_inline_note(self) -> None:
        for path in (*OFF_PATHS, "//"):
            with self.subTest(path=path):
                self.assertIsNone(academy_inline_utm_content(path))

    def test_the_shell_head_has_no_academy_banner(self) -> None:
        # The top announcement strip is gone everywhere: the shared shell head
        # must not include the retired banner partial or its class.  Pure
        # source read, so the fast owner-behaviour gate can run it without a DB.
        head = Path("templates/core/_site_shell_head.html").read_text(encoding="utf-8")
        self.assertNotIn("_academy_banner.html", head)
        self.assertNotIn("academy-banner", head)

    def test_the_excluded_trees_win_over_an_allowlist_entry(self) -> None:
        mistakes = {"/academy/": "x", "/academy/ai-engineering/": "x", "/accounts/login/": "x"}
        with mock.patch.dict(ACADEMY_INLINE_LINK_PATHS, mistakes):
            for path in mistakes:
                with self.subTest(path=path):
                    self.assertIsNone(academy_inline_utm_content(path))
        with mock.patch.dict(ACADEMY_INLINE_LINK_PATHS, {"/academy-faq/": "y"}):
            self.assertEqual(academy_inline_utm_content("/academy-faq/"), "y")


class AcademyInlineNoteTests(TestCase):
    def note(self, path: str) -> str:
        return render_to_string(
            "core/_academy_inline_note.html", {"request": RequestFactory().get(path)}
        )

    def test_the_inline_note_is_drawn_on_every_allowlisted_path(self) -> None:
        for path, utm_content in EXPANSION_TABLE.items():
            with self.subTest(path=path):
                markup = self.note(path)
                notes = list(INLINE_NOTE.finditer(markup))
                self.assertEqual(len(notes), 1)
                self.assertNotIn("<aside", markup)
                self.assertNotIn("site-announcement", markup)
                self.assertNotIn("academy-banner", markup)
                self.assertEqual(link_href(notes[0].group("inner")), inline_href(utm_content))

    def test_the_inline_note_is_plain_prose_and_one_link_only(self) -> None:
        markup = self.note("/wiki")
        notes = list(INLINE_NOTE.finditer(markup))
        self.assertEqual(len(notes), 1)
        inner = notes[0].group("inner")
        for forbidden in (
            "<img",
            "<svg",
            "<button",
            "<script",
            "<input",
            'role="dialog"',
            "aria-modal",
            "tabindex",
            "onclick",
        ):
            self.assertNotIn(forbidden, inner)
        self.assertTrue(
            urljoin("https://datatalks.club/", link_href(inner)).startswith(
                "https://datatalks.club/academy/"
            ),
            link_href(inner),
        )

    def test_the_link_query_preserves_the_utm_scheme(self) -> None:
        markup = self.note("/wiki")
        parts = urlsplit(link_href(markup))
        self.assertEqual(
            (parts.scheme, parts.netloc, parts.path, parts.fragment),
            ("", "", "/academy/ai-engineering/", ""),
        )
        self.assertEqual(
            parse_qs(parts.query),
            {
                "utm_source": ["datatalks.club"],
                "utm_medium": ["banner"],
                "utm_campaign": ["academy-ai-eng-2027"],
                "utm_content": ["wiki"],
            },
        )

    def test_the_inline_note_stays_off_everywhere_else(self) -> None:
        for path in OFF_PATHS:
            with self.subTest(path=path):
                self.assertEqual(self.note(path).strip(), "")

    def test_the_homepage_has_no_top_banner_and_no_inline_note(self) -> None:
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        page = response.content.decode()
        self.assertNotIn("data-academy-banner", page)
        self.assertNotIn("data-academy-guide-note", page)
        self.assertNotIn("data-academy-inline-note", page)
        self.assertNotIn("See the Academy program", page)

    def test_hub_pages_render_inline_note_without_top_banner(self) -> None:
        for path, utm_content in (("/wiki", "wiki"),):
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 200)
                page = response.content.decode()
                self.assertNotIn("data-academy-banner", page)
                self.assertNotIn("data-academy-guide-note", page)
                notes = list(INLINE_NOTE.finditer(page))
                self.assertEqual(len(notes), 1)
                self.assertEqual(link_href(notes[0].group("inner")), inline_href(utm_content))

    def test_events_index_has_no_inline_note(self) -> None:
        for path in ("/events", "/events/past"):
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 200)
                page = response.content.decode()
                self.assertNotIn("data-academy-banner", page)
                self.assertNotIn("data-academy-guide-note", page)
                self.assertNotIn("data-academy-inline-note", page)
                self.assertNotIn("Looking for structured, full-time training?", page)

    def test_podcast_hub_has_no_inline_note(self) -> None:
        response = self.client.get("/podcast")
        self.assertEqual(response.status_code, 200)
        page = response.content.decode()
        self.assertNotIn("data-academy-banner", page)
        self.assertNotIn("data-academy-guide-note", page)
        self.assertNotIn("data-academy-inline-note", page)
        self.assertNotIn("Looking for structured, full-time training?", page)

    def test_podcast_detail_has_no_inline_note(self) -> None:
        episode = catalogue.podcasts()[0]
        response = self.client.get(episode["public_path"])
        self.assertEqual(response.status_code, 200)
        page = response.content.decode()
        self.assertNotIn("data-academy-inline-note", page)
        self.assertNotIn("Looking for structured, full-time training?", page)

    def test_off_pages_have_no_top_banner_and_no_inline_note(self) -> None:
        off_article = next(
            article["public_path"]
            for article in catalogue.articles()
            if article["public_path"] not in ACADEMY_INLINE_LINK_PATHS
        )
        for path in (off_article, "/academy/ai-engineering/", "/blog/not-a-real-article.html"):
            with self.subTest(path=path):
                page = self.client.get(path).content.decode()
                self.assertNotIn("data-academy-banner", page)
                self.assertNotIn("data-academy-guide-note", page)
                self.assertNotIn("data-academy-inline-note", page)

    def test_the_studio_announcement_keeps_its_own_contract(self) -> None:
        update_site_settings(
            updates=[
                {"key": ANNOUNCEMENT_ENABLED_KEY, "value": True, "expected_revision": 0},
                {
                    "key": ANNOUNCEMENT_MESSAGE_KEY,
                    "value": "Community office hours",
                    "expected_revision": 0,
                },
            ],
            source="studio",
            idempotency_key="academy-banner-test-studio-announcement",
            actor_ref="user:114",
        )

        home = self.client.get("/").content.decode()
        self.assertIn('aria-label="Site announcement"', home)
        self.assertNotIn("data-academy-banner", home)
        events = self.client.get("/events").content.decode()
        self.assertIn('aria-label="Site announcement"', events)
        self.assertNotIn("data-academy-banner", events)
        self.assertNotIn("data-academy-inline-note", events)

    def test_the_inline_note_has_its_style_in_the_design_system(self) -> None:
        design_system = Path("core/static/core/css/design-system.css").read_text(encoding="utf-8")
        self.assertIn(".academy-inline-note {", design_system)
