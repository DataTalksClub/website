"""The Academy AI Engineering 2027 bar: only where it is allowlisted, and as what.

The bar announces a course that starts in April 2027, on the ranking pages
that already get search traffic (Marketing brief, 2026-11-28).  It has to be
exact -- the copy Alexey approved, and one link whose ``utm_content`` names
the page -- and it has to stay off everything else: the Academy itself, where
it would point a page at itself, and every path that is not on the list.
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
    ACADEMY_BANNER_PATHS,
    ACADEMY_GUIDE_NOTE_PATHS,
    academy_banner_utm_content,
    academy_guide_note_slug,
)
from core.site_settings import (
    ANNOUNCEMENT_ENABLED_KEY,
    ANNOUNCEMENT_MESSAGE_KEY,
    update_site_settings,
)

# English variant A, approved 2026-11-28 (t426u); "live" dropped 2026-12-03 (owner: unclear).
BANNER_BODY = (
    "From April 2027 we will teach a full-time AI Engineering course in English. "
    "Experienced developers in Germany can join in Berlin or online."
)
BANNER_LABEL = "See the Academy program"
# Section 2 of the brief: the primary table, then the secondary table.
BRIEF_TABLE = {
    "/": "home",
    "/blog/data-engineering-zoomcamp.html": "data-engineering-zoomcamp",
    "/blog/free-data-engineering-courses.html": "free-data-engineering-courses",
    "/blog/machine-learning-zoomcamp.html": "machine-learning-zoomcamp",
    "/docs/courses/data-engineering-zoomcamp/": "docs-data-engineering-zoomcamp",
    "/blog/mlops-zoomcamp.html": "mlops-zoomcamp",
    "/blog/llm-zoomcamp.html": "llm-zoomcamp",
    "/blog/free-machine-learning-courses.html": "free-machine-learning-courses",
    "/blog/guide-to-free-online-courses-at-datatalks-club.html": "guide-to-free-online-courses",
    "/blog/ai-dev-tools-zoomcamp.html": "ai-dev-tools-zoomcamp",
    "/books/llm-engineer-s-handbook.html": "llm-engineer-s-handbook",
    "/blog/open-source-free-ai-agent-evaluation-tools.html": (
        "open-source-free-ai-agent-evaluation-tools"
    ),
    "/docs/courses/mlops-zoomcamp/": "docs-mlops-zoomcamp",
    "/docs/courses/llm-zoomcamp/": "docs-llm-zoomcamp",
    "/docs/courses/ai-dev-tools-zoomcamp/": "docs-ai-dev-tools-zoomcamp",
    "/wiki/analytics-engineering-roadmap": "analytics-engineering-roadmap",
    "/docs/courses/ml-zoomcamp/": "docs-ml-zoomcamp",
    "/wiki/llm-rag-production-roadmap": "llm-rag-production-roadmap",
    "/wiki/data-engineer-roadmap": "data-engineer-roadmap",
}
# Internal-link expansion, 2026-12-06: groups 1, 2, 4 and 5 of the intake.
EXPANSION_TABLE = {
    "/podcast/s07/e05-machine-learning-system-design-interview": (
        "podcast-s07-e05-machine-learning-system-design-interview"
    ),
    "/podcast/s20/e02-kaggle-grandmaster-to-production-ml-and-education": (
        "podcast-s20-e02-kaggle-grandmaster-to-production-ml-and-education"
    ),
    "/podcast/s04/e01-from-software-engineer-to-machine-learning": (
        "podcast-s04-e01-from-software-engineer-to-machine-learning"
    ),
    "/podcast/s04/e04-building-mlops-startup": "podcast-s04-e04-building-mlops-startup",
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
    "/events": "events",
    "/wiki": "wiki",
    "/podcast": "podcast",
    "/docs/general/": "docs-general",
    "/docs/general": "docs-general",
}
GUIDE_NOTE_PATHS = (
    "/faq/data-engineering-zoomcamp.html",
    "/docs/courses/zoomcamp-logistics/",
    "/docs/courses/zoomcamp-logistics",
    "/docs/courses/zoomcamp-logistics/certification/",
    "/docs/courses/zoomcamp-logistics/certification",
    "/docs/courses/zoomcamp-logistics/asking-questions/",
    "/docs/courses/zoomcamp-logistics/asking-questions",
)
GUIDE_NOTE_HREF = "/academy/guides/zoomcamps-vs-academy/"
# Section 3 of the brief, the signed-in surfaces it names, and the shapes a
# looser rule (a prefix, a substring) would have let through.
OFF_PATHS = (
    "/academy",
    "/academy/",
    "/academy/ai-engineering/",
    "/academy/bildungsgutschein/",
    "/blog/slack-communities.html",
    "/people/alexey-grigorev/",
    "/people/alexey-grigorev",
    "/accounts/login/",
    "/accounts/signup/",
    "/accounts/password-reset/",
    "/studio/",
    "/api/v1/admin/settings",
    "/admin/",
    "/slack",
    "/courses",
    "/courses/ml-zoomcamp/",
    "/events/",
    "/wiki/",
    "/podcast/",
    "/docs/general/more",
    "/terms",
    "/blog/",
    "/docs/courses/data-engineering-zoomcamp",
    "/docs/courses/data-engineering-zoomcamp/getting-started/",
    "/blog/data-engineering-zoomcamp.html/",
    "/wiki/analytics-engineering-roadmap/",
    "/wiki/analytics-engineering-roadmap/more",
    "/Blog/data-engineering-zoomcamp.html",
)

BANNER = re.compile(
    r'<aside class="site-announcement academy-banner"[^>]*>(?P<inner>.*?)</aside>',
    re.S,
)
LINK = re.compile(r"<a\b(?P<attributes>[^>]*)>(?P<label>.*?)</a>", re.S)


def banner_href(utm_content: str) -> str:
    """The link as the browser reads it: the ampersands Django escaped, decoded."""

    return (
        "/academy/ai-engineering/?utm_source=datatalks.club&utm_medium=banner"
        f"&utm_campaign=academy-ai-eng-2027&utm_content={utm_content}"
    )


def banner_inner(markup: str) -> str:
    banner = BANNER.search(markup)
    assert banner is not None, markup
    return banner.group("inner")


def link_href(inner: str) -> str:
    link = LINK.search(inner)
    assert link is not None, inner
    href = re.search(r'href="([^"]+)"', link.group("attributes"))
    assert href is not None, link.group("attributes")
    return html.unescape(href.group(1))


class AcademyBannerAllowlistTests(SimpleTestCase):
    def test_the_allowlist_is_the_brief_table(self) -> None:
        self.assertEqual(ACADEMY_BANNER_PATHS, {**BRIEF_TABLE, **EXPANSION_TABLE})
        self.assertEqual(len(BRIEF_TABLE), 19)

    def test_the_guide_note_paths_are_exact_and_never_overlap_the_banner(self) -> None:
        self.assertEqual(set(ACADEMY_GUIDE_NOTE_PATHS), set(GUIDE_NOTE_PATHS))
        self.assertFalse(set(ACADEMY_GUIDE_NOTE_PATHS) & set(ACADEMY_BANNER_PATHS))
        for path in GUIDE_NOTE_PATHS:
            self.assertIsNotNone(academy_guide_note_slug(path))
            self.assertIsNone(academy_banner_utm_content(path))
        for path in ("/academy/", "/people/alexey-grigorev", "/slack", "/terms", "/docs/courses/"):
            self.assertIsNone(academy_guide_note_slug(path))
            self.assertIsNone(academy_banner_utm_content(path))

    def test_every_allowlisted_path_answers_its_own_utm_content(self) -> None:
        for path, utm_content in {**BRIEF_TABLE, **EXPANSION_TABLE}.items():
            with self.subTest(path=path):
                self.assertEqual(academy_banner_utm_content(path), utm_content)

    def test_nothing_else_shows_the_bar(self) -> None:
        # "//" is read as the homepage by a request object, so it is only a rule input.
        for path in (*OFF_PATHS, "//"):
            with self.subTest(path=path):
                self.assertIsNone(academy_banner_utm_content(path))

    def test_the_excluded_trees_win_over_an_allowlist_entry(self) -> None:
        """The Academy, account and Studio trees stay off even if a path lands in the table."""

        mistakes = {"/academy/": "x", "/academy/ai-engineering/": "x", "/accounts/login/": "x"}
        with mock.patch.dict(ACADEMY_BANNER_PATHS, mistakes):
            for path in mistakes:
                with self.subTest(path=path):
                    self.assertIsNone(academy_banner_utm_content(path))
        # A sibling just outside those trees is still read from the table.
        with mock.patch.dict(ACADEMY_BANNER_PATHS, {"/academy-faq/": "y"}):
            self.assertEqual(academy_banner_utm_content("/academy-faq/"), "y")


class AcademyBannerShellTests(TestCase):
    def bar(self, path: str) -> str:
        """The bar's own partial for a request at ``path``: no page around it."""

        return render_to_string(
            "core/_academy_banner.html", {"request": RequestFactory().get(path)}
        )

    def test_the_shell_head_holds_the_bar_in_the_announcement_slot(self) -> None:
        head = Path("templates/core/_site_shell_head.html").read_text(encoding="utf-8")
        include = '{% include "core/_academy_banner.html" %}'

        # Under the masthead, in the slot, after the Studio announcement, once.
        self.assertLess(head.index("</header>"), head.index('aria-label="Site announcement"'))
        self.assertLess(head.index('aria-label="Site announcement"'), head.index(include))
        self.assertEqual(head.count(include), 1)

    def test_the_guide_note_links_the_zoomcamps_versus_academy_guide(self) -> None:
        for path in GUIDE_NOTE_PATHS:
            with self.subTest(path=path):
                markup = self.bar(path)
                self.assertNotIn("data-academy-banner", markup)
                self.assertEqual(markup.count("data-academy-guide-note"), 1)
                self.assertEqual(link_href(banner_inner(markup)), GUIDE_NOTE_HREF)
                self.assertIn(">the Academy</a>", markup)
                self.assertNotIn("utm_", markup)

    def test_the_bar_is_drawn_on_every_allowlisted_path(self) -> None:
        for path, utm_content in {**BRIEF_TABLE, **EXPANSION_TABLE}.items():
            with self.subTest(path=path):
                banners = list(BANNER.finditer(self.bar(path)))
                self.assertEqual(len(banners), 1)
                self.assertIn(BANNER_BODY, banners[0].group("inner"))
                self.assertEqual(link_href(banners[0].group("inner")), banner_href(utm_content))

    def test_the_bar_is_text_and_one_link_only(self) -> None:
        inner = banner_inner(self.bar("/"))
        link = (
            f'<a class="academy-banner-link" '
            f'href="{html.escape(banner_href("home"), quote=True)}">{BANNER_LABEL}</a>'
        )
        # The whole bar, whitespace aside: the sentence pair, the link, nothing else.
        self.assertEqual(
            " ".join(inner.split()),
            f'<div class="shell"> <p>{BANNER_BODY} {link}</p> </div>',
        )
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
        # The Academy lives on the main site: the link resolves under
        # https://datatalks.club/academy/ and nowhere else.
        self.assertTrue(
            urljoin("https://datatalks.club/", link_href(inner)).startswith(
                "https://datatalks.club/academy/"
            ),
            link_href(inner),
        )

    def test_the_link_query_is_the_brief_scheme(self) -> None:
        inner = banner_inner(self.bar("/blog/mlops-zoomcamp.html"))
        parts = urlsplit(link_href(inner))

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
                "utm_content": ["mlops-zoomcamp"],
            },
        )

    def test_the_bar_stays_off_everywhere_else(self) -> None:
        for path in OFF_PATHS:
            with self.subTest(path=path):
                self.assertEqual(self.bar(path).strip(), "")

    def test_the_homepage_first_html_carries_the_bar_under_the_masthead(self) -> None:
        response = self.client.get("/")

        self.assertEqual(response.status_code, 200)
        page = response.content.decode()
        banners = list(BANNER.finditer(page))
        self.assertEqual(len(banners), 1)
        self.assertEqual(link_href(banners[0].group("inner")), banner_href("home"))
        self.assertLess(page.index("</header>"), banners[0].start())
        self.assertLess(banners[0].end(), page.index('<main id="main-content"'))
        # The bar is the homepage's only Academy pointer.
        self.assertNotIn("See the Academy</a>", page)
        self.assertNotIn('id="academy-comparison"', page)

    def test_a_real_allowlisted_article_page_carries_the_bar(self) -> None:
        """The reference fixture happens to hold one of the brief's own articles."""

        paths = [
            article["public_path"]
            for article in catalogue.articles()
            if article["public_path"] in BRIEF_TABLE
        ]
        self.assertTrue(paths, "the reference fixture no longer holds an allowlisted article")
        for path in paths:
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 200)
                page = response.content.decode()
                banners = list(BANNER.finditer(page))
                self.assertEqual(len(banners), 1)
                self.assertEqual(
                    link_href(banners[0].group("inner")), banner_href(BRIEF_TABLE[path])
                )
                self.assertLess(page.index("</header>"), banners[0].start())
                self.assertLess(banners[0].end(), page.index('<main id="main-content"'))

    def test_a_page_outside_the_allowlist_has_no_bar(self) -> None:
        """A real article, the Academy's own program page and a lost visitor's 404."""

        # The bar's own class name also names its link style in the inline design
        # system, so pages are read through the hook only the markup carries.
        off_article = next(
            article["public_path"]
            for article in catalogue.articles()
            if article["public_path"] not in ACADEMY_BANNER_PATHS
        )
        for path in (off_article, "/academy/ai-engineering/", "/blog/not-a-real-article.html"):
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertNotIn("data-academy-banner", response.content.decode())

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

        # On an allowlisted page both show: the site-wide announcement, the bar under it.
        home = self.client.get("/").content.decode()
        studio = home.index('aria-label="Site announcement"')
        bar = BANNER.search(home)
        assert bar is not None
        self.assertLess(home.index("</header>"), studio)
        self.assertLess(studio, bar.start())
        self.assertLess(bar.end(), home.index('<main id="main-content"'))
        # Elsewhere only the site-wide announcement shows.
        events = self.client.get("/events").content.decode()
        self.assertIn('aria-label="Site announcement"', events)
        self.assertIn("data-academy-banner", events)
        courses = self.client.get("/courses").content.decode()
        self.assertIn('aria-label="Site announcement"', courses)
        self.assertNotIn("data-academy-banner", courses)

    def test_the_link_has_its_style_in_the_design_system(self) -> None:
        design_system = Path("core/static/core/css/design-system.css").read_text(encoding="utf-8")

        self.assertIn(".academy-banner-link {", design_system)
