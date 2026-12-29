"""The Academy pages: synced content, rendered in the site's own shell."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from pathlib import Path
from unittest import mock

from community_base.content_sync.checkout import ImmutableCheckout
from community_base.content_sync.media import media_store
from community_base.content_sync.models import SyncStatus
from community_base.content_sync.orchestration import sync_content_source
from community_base.content_sync.parsers import get_parser
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import resolve

from academy.calendars import calendar_for
from academy.tests import content as fixture
from content import catalogue
from content.models import SyncedDocument
from content.sync_parsers.base import ContentParserError

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
#: Before the synthetic sessions (21 to 23 November 2026), so all three are upcoming.
BEFORE_SESSIONS = datetime(2026, 11, 1, tzinfo=UTC)
#: After the last synthetic session has ended, so none is upcoming.
AFTER_SESSIONS = datetime(2026, 12, 1, tzinfo=UTC)
#: The forms' endpoints on this site (``academy.api``).
API = "/academy/api"

SITEMAP_PAGES = (
    "/academy",
    "/academy/agentic-engineering",
    "/academy/ai-engineering",
    "/academy/guides",
    "/academy/sessions",
    "/academy/sessions/materials",
    "/academy/bildungsgutschein",
    "/academy/faq",
    "/academy/privacy",
    "/academy/impressum",
    "/academy/guides/synthetic",
    "/academy/sessions/recap",
)
ALL_PAGES = (*SITEMAP_PAGES, "/academy/confirm")
#: The public overview PDFs, in the sitemap after the pages: AI Engineering
#: first, each program's English file before its German one.
OVERVIEW_PDFS = (
    "/academy/ai-engineering/overview.pdf",
    "/academy/ai-engineering/overview-de.pdf",
    "/academy/agentic-engineering/overview.pdf",
    "/academy/agentic-engineering/overview-de.pdf",
)
TEMPLATES = (
    "home",
    "program",
    "sessions",
    "materials",
    "confirm",
    "guide",
    "faq",
    "legal",
)
#: Where a page drawn with the blog's article template starts its reading band.
READING_BAND = 'class="band band-lavender article-read"'
#: The pages drawn with the site's shared templates (``academy.views.SHARED_TEMPLATES``):
#: the article index lists like the blog index, an article reads like a blog post.
SHARED_TEMPLATE_HEADERS = {
    "/academy/guides": ("band band-cream collection-hero", "band band-lavender"),
    "/academy/guides/synthetic": (
        "band band-cream article-hero",
        "band band-lavender article-read",
    ),
    "/academy/sessions/recap": ("band band-cream article-hero", "band band-lavender article-read"),
}


def _clear_academy() -> None:
    SyncedDocument.objects.filter(content_kind__in=("academy_page", "academy_shared")).delete()
    SyncedDocument.objects.filter(
        content_kind="media", stable_key__startswith="images/academy"
    ).delete()


def _session_events() -> dict[int, str]:
    """The synthetic sessions as site events in their series; their page paths."""

    from community_base.events.models import Event, EventSeries

    from events.identity import create_event_identity
    from test_support.event_pictures import TEST_EVENT_PICTURE

    series = EventSeries.objects.create(
        name="Synthetic Series", slug="synthetic-series", cadence="none"
    )
    paths = {}
    for number in (1, 2, 3):
        event = create_event_identity(
            picture=TEST_EVENT_PICTURE,
            title=f"Synthetic Series #{number}: Session {number}",
            event_type="webinar",
            speakers=[("janedoe", "Jane Doe")],
            description="What the session is about.",
            starts_at=datetime(2026, 11, 20 + number, 16, tzinfo=UTC),
        )
        Event.objects.filter(pk=event.pk).update(event_series=series, series_position=number)
        paths[number] = f"/events/{event.public_id}/{event.slug}"
    return paths


class EmptyAcademyTests(TestCase):
    def setUp(self) -> None:
        _clear_academy()

    def test_an_empty_database_has_no_academy_and_no_fallback(self) -> None:
        for path in (
            *ALL_PAGES,
            "/academy/sessions/session-1.ics",
            "/academy/sitemap.xml",
            "/sitemaps/academy.xml",
            "/academy/layoff-proof",
        ):
            with self.subTest(path=path):
                self.assertEqual(self.client.get(path).status_code, 404)

    def test_the_raw_build_path_is_gone(self) -> None:
        retired = REPOSITORY_ROOT / "academy/management/commands/publish_academy.py"
        self.assertFalse(retired.exists())
        # The Astro build's rows were dropped after their rollback window.
        from django.db import connection

        self.assertNotIn("academy_publishedresource", connection.introspection.table_names())
        for path in ("/academy/_astro/app.js", "/academy/favicon.svg", "/academy/robots.txt"):
            with self.subTest(path=path):
                self.assertEqual(self.client.get(path).status_code, 404)


class AcademyPageTests(TestCase):
    def setUp(self) -> None:
        _clear_academy()
        fixture.publish()

    def test_every_page_renders_in_the_site_shell(self) -> None:
        for path in ALL_PAGES:
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.resolver_match.app_name, "academy")
                body = response.content.decode()
                self.assertIn('<header class="masthead">', body)
                header, content = SHARED_TEMPLATE_HEADERS.get(
                    path,
                    (
                        "band band-cream content-page-header",
                        "band band-lavender content-page-content",
                    ),
                )
                self.assertIn(f'class="{header}', body)
                self.assertIn(f'class="{content}', body)
                self.assertIn("site-footer", body)
                self.assertEqual(body.count("<style>"), 1)
                # Only the site's shared design-system sheets, never an
                # Academy stylesheet of its own.
                sheets = re.findall(r'rel="stylesheet" href="([^"]+)"', body)
                self.assertTrue(sheets)
                self.assertTrue(all("/core/css/" in sheet for sheet in sheets), sheets)
                self.assertEqual(len(re.findall(r"<h1\b", body)), 1)
                # The site-wide Academy stripe would link the page to itself.
                self.assertNotIn("data-academy-cta", body)

    def test_landing_has_jam_challenge_meta_tag_in_head(self) -> None:
        response = self.client.get("/academy")
        self.assertEqual(response.status_code, 200)
        head = response.content.decode().split("</head>", 1)[0]
        self.assertIn('<meta name="jam-challenge" content="jam-444e28b0f5">', head)

    def test_page_fetches_the_pages_once(self) -> None:
        """One GET /academy/ fetches the sorted pages once, not twice.

        ``views.page`` used to call ``academy_pages()`` to find the record and
        again to build the context; the second call re-sorted every page and
        could pay another sync-stamp query.
        """

        real_pages = catalogue.academy_pages
        with mock.patch.object(catalogue, "academy_pages", side_effect=real_pages) as fetched:
            response = self.client.get("/academy")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(fetched.call_count, 1)

    def test_pages_carry_no_academy_bar_and_one_footer(self) -> None:
        # The Academy sub-nav bar was removed (owner, 2026-11-24): the site
        # masthead's Academy link and the pages' own links do the navigating.
        for path in ALL_PAGES:
            with self.subTest(path=path):
                body = self.client.get(path).content.decode()
                self.assertNotIn("academy-bar", body)
                # One footer, the site's: no Academy link footer and no copyright line.
                self.assertNotIn("academy-links", body)
                self.assertNotIn("©", body)
                # Every page below the Academy home carries the trail; the
                # home, the email confirmation step and the article index (a
                # hub, like the blog index) do not.
                if path in {"/academy", "/academy/confirm", "/academy/guides"}:
                    self.assertNotIn('breadcrumbs" aria-label="Breadcrumb"', body)
                else:
                    self.assertIn('breadcrumbs" aria-label="Breadcrumb"', body)

    def test_home_keeps_its_anchors_and_the_funding_notice(self) -> None:
        home = self.client.get("/academy").content.decode()
        for anchor in ('id="hero"', 'id="tracks"', 'id="facts"', 'id="funding"'):
            self.assertIn(anchor, home)
        funding = home[home.index('id="funding"') :]
        funding = funding[: funding.index("</section>")]
        self.assertIn("Synthetic home funding", funding)
        self.assertIn("Synthetic home funding text.", funding)
        self.assertIn('href="/academy/bildungsgutschein">Synthetic home guide →</a>', funding)
        # The hero's one action points to the one waitlist form at the end.
        hero = home[: home.index("content-page-content")]
        self.assertIn('href="#signup-hero"', hero)
        self.assertNotIn("data-academy-signup", hero)
        self.assertIn('id="signup-hero"', home)
        program = self.client.get("/academy/agentic-engineering").content.decode()
        self.assertIn('id="funding"', program)
        self.assertIn('href="/academy/bildungsgutschein">Synthetic funding guide</a>', program)
        self.assertIn('href="https://example.invalid/funding">Synthetic funding link</a>', program)

    def test_every_pending_state_carries_the_confirmation_notice(self) -> None:
        notice = "Synthetic important: confirm your email or get nothing."
        # Each signup card says it in its form and again in its success state.
        for path, cards in (
            ("/academy", 1),
            # Each program page holds two: the waitlist and the syllabus by email.
            ("/academy/agentic-engineering", 2),
            ("/academy/ai-engineering", 2),
            # The sessions page holds no form: people register on the events.
            ("/academy/sessions", 0),
            ("/academy/sessions/materials?session=1", 1),
        ):
            with self.subTest(path=path):
                body = self.client.get(path).content.decode()
                # Only after submitting: the empty form does not carry it
                # (owner, 2026-11-24), the success state does.
                self.assertEqual(body.count("data-confirm-notice"), cards)
                self.assertEqual(body.count(notice), cards)
                for form in body.split("<form ")[1:]:
                    self.assertNotIn(notice, form.split("</form>")[0])
                for success in body.split("data-success hidden")[1:]:
                    self.assertIn(notice, success.split("</div>\n  </div>")[0])

    def test_program_pages_close_with_the_other_track_and_no_sticky_bar(self) -> None:
        program = self.client.get("/academy/ai-engineering").content.decode()
        # The floating waitlist bar was removed (owner, 2026-11-24).
        self.assertNotIn("data-academy-sticky", program)
        # The questions come last, right before the closing waitlist.
        self.assertLess(program.index('id="related-heading"'), program.index('id="faq-heading"'))
        self.assertLess(program.index('id="faq-heading"'), program.index('id="join-heading"'))
        self.assertIn("Synthetic other track?", program)
        self.assertIn('href="/academy/agentic-engineering">Agentic Engineering</a>', program)
        self.assertIn(f'<a href="mailto:{fixture.CONTACT}">', program)
        for path in ("/academy", "/academy/sessions", "/academy/faq"):
            self.assertNotIn("data-academy-sticky", self.client.get(path).content.decode())

    @mock.patch("academy.presentation.timezone.now", return_value=BEFORE_SESSIONS)
    def test_the_sessions_page_opens_on_registration(self, _now: mock.Mock) -> None:
        paths = _session_events()
        body = self.client.get("/academy/sessions").content.decode()
        header = body[: body.index("content-page-content")]
        self.assertIn('href="#register"', header)
        self.assertEqual(header.count('<li class="list-row">'), 3)
        # Registration is the first chapter under the header: each session's
        # link to its event page, where the site's own registration card is.
        content = body[body.index("content-page-content") :]
        first = content[: content.index("</section>")]
        self.assertIn('id="final-heading"', first)
        self.assertIn('id="register"', first)
        for path in paths.values():
            self.assertIn(f'href="{path.rstrip("/")}"', first)
        self.assertEqual(first.count(">Register for this session</a>"), 3)
        self.assertEqual(first.count("cta cta-primary cta-compact"), 3)
        self.assertNotIn("No sessions are scheduled right now", body)
        # No form of its own any more, and nothing posts to the signup backend.
        self.assertEqual(body.count("data-academy-sessions"), 0)
        self.assertNotIn("<form", body)
        self.assertNotIn("academy/academy.js", body)
        self.assertEqual(body.count('class="list-row academy-session"'), 3)
        # The home page's session rows link the same event pages.
        home = self.client.get("/academy").content.decode()
        sessions = home[home.index('id="sessions"') :]
        sessions = sessions[: sessions.index("</section>")]
        for path in paths.values():
            self.assertIn(f'href="{path}">Register for this session →</a>', sessions)

    @mock.patch("academy.presentation.timezone.now", return_value=AFTER_SESSIONS)
    def test_the_sessions_page_says_so_when_no_session_is_left(self, _now: mock.Mock) -> None:
        _session_events()
        body = self.client.get("/academy/sessions").content.decode()
        # Nothing to choose: no "Choose my sessions" action and no empty slab.
        self.assertNotIn('href="#register"', body)
        self.assertNotIn('class="featured academy-join academy-register"', body)
        self.assertNotIn('id="final-heading"', body)
        self.assertNotIn("Register for this session", body)
        # The first chapter is the shared information callout instead; it keeps
        # the anchors older links point to.
        content = body[body.index("content-page-content") :]
        first = content[: content.index("</section>")]
        self.assertIn('id="join"', first)
        self.assertIn('id="register"', first)
        self.assertIn('<div class="callout callout-info">', first)
        self.assertIn("<strong>No sessions are scheduled right now</strong>", first)
        # The sessions themselves are still listed, in the header and below.
        header = body[: body.index("content-page-content")]
        self.assertEqual(header.count('<li class="list-row">'), 3)
        self.assertEqual(body.count('class="list-row academy-session"'), 3)

    def test_the_key_facts_are_two_rows_of_three_on_every_wide_screen(self) -> None:
        # The title block is the content column at every desktop width: one
        # row of six left each value a 121px column ("Format" on five lines).
        styles = (REPOSITORY_ROOT / "academy/templates/academy/_styles.html").read_text(
            encoding="utf-8"
        )
        facts = styles[styles.index(".academy-facts {") : styles.index(".academy-facts dt {")]
        self.assertIn("grid-template-columns: repeat(2, minmax(0, 1fr));", facts)
        self.assertIn("grid-template-columns: repeat(3, minmax(0, 1fr));", facts)
        self.assertNotIn("repeat(6", facts)
        self.assertEqual(facts.count("@media"), 1)

    def test_a_session_without_a_linked_event_offers_no_link(self) -> None:
        body = self.client.get("/academy/sessions").content.decode()
        self.assertNotIn("Register for this session", body)

    def test_the_german_guide_points_to_the_english_page(self) -> None:
        guide = self.client.get("/academy/bildungsgutschein").content.decode()
        self.assertIn('<html lang="de"', guide)
        note = guide[guide.index('class="callout callout-info academy-english"') :]
        note = note[: note.index("</p>")]
        self.assertIn('lang="en"', note)
        self.assertIn("Synthetic: for English, check this page:", note)
        self.assertIn('href="/academy#funding">Synthetic English page</a>', note)

    def test_an_article_reads_as_prose_and_closes_on_the_waitlist(self) -> None:
        response = self.client.get("/academy/sessions/recap")
        self.assertEqual(response.status_code, 200)
        body = response.content.decode()
        header = body[: body.index(READING_BAND)]
        self.assertIn('<h1 id="article-heading">Synthetic recap heading</h1>', header)
        self.assertIn("Synthetic recap lead.", header)
        self.assertIn('<time datetime="2026-11-23">Nov 23, 2026</time>', header)
        self.assertIn("1 min read", header)
        self.assertIn("Synthetic Author", header)
        # A session recap sits under the sessions page its URL is under, not
        # under the article index; the trail stops there and the h1 names it.
        self.assertIn('href="/academy/sessions">Synthetic Series</a>', header)
        # The trail's root is the Academy's short name, not the brand.
        self.assertIn('href="/academy">Synthetic wordmark</a>', header)
        self.assertNotIn('<li aria-current="page">', header)
        content = body[body.index(READING_BAND) :]
        self.assertIn('<h2 id="synthetic-recap-section">Synthetic recap section</h2>', content)
        self.assertIn('<a href="/academy/ai-engineering">a program</a>', content)
        self.assertIn("<li>synthetic point</li>", content)
        # A marked standalone link in the body is the shared secondary action.
        self.assertIn(
            '<p class="prose-action"><a class="cta cta-secondary interactive-lift" '
            'rel="noopener noreferrer" href="https://example.invalid/apply">'
            "Synthetic body action</a></p>",
            content,
        )
        self.assertNotIn("{.button}", body)
        self.assertIn('href="/academy/agentic-engineering">Synthetic AE program</a>', content)
        # The pages it points on to are the wiki's related cards, each with the
        # summary the linked page's own record gives (none for an outside page).
        related = content[content.index('id="related-heading"') :]
        related = related[: related.index("</section>")]
        self.assertIn("Synthetic read next", related)
        self.assertEqual(related.count('interactive-lift related-card"'), 2)
        self.assertIn("<p>Agentic Engineering synthetic description.</p>", related)
        self.assertEqual(related.count("<p>"), 1)
        self.assertIn('href="https://example.invalid/post">Synthetic outside link</a>', content)
        # A table scrolls inside the system's named frame.
        self.assertIn(
            '<div class="prose-scroll" role="region" tabindex="0" aria-label="Table 1">',
            content,
        )
        self.assertIn('id="faq-1"', content)
        self.assertIn("Synthetic recap question?", content)
        # One closing action, to the waitlist card on the home page.
        closing = content[content.index('id="join-heading"') :]
        closing = closing[: closing.index("</section>")]
        self.assertIn("Synthetic recap closing text.", closing)
        self.assertIn('href="/academy#signup-hero"', closing)
        self.assertIn("Join the synthetic list", closing)
        self.assertEqual(content.count('id="join-heading"'), 1)
        # The closing action is the site's closing stripe, the one primary action.
        self.assertEqual(content.count('class="band band-ink"'), 1)
        self.assertEqual(content.count("cta cta-primary"), 1)
        self.assertNotIn("data-academy-signup", body)
        self.assertContains(
            response,
            '<link rel="canonical" href="https://datatalks.club/academy/sessions/recap">',
            html=False,
        )
        self.assertNotContains(response, "noindex")

    def test_a_recap_without_a_recording_says_it_is_coming_and_links_the_slides(self) -> None:
        body = self.client.get("/academy/sessions/recap").content.decode()
        content = body[body.index(READING_BAND) :]
        media = content[content.index("data-session-media") :]
        media = media[: media.index("</section>")]
        self.assertIn("Recording and slides", media)
        self.assertIn("data-recording-pending", media)
        self.assertIn("Recording coming soon", media)
        self.assertIn('href="/images/academy/slides/session-1.pdf"', media)
        self.assertIn("View the slides (PDF)", media)
        # No player: the site footer links the community's YouTube channel on
        # every page, so the check is for an embed, not for the word.
        for marker in ("youtube.com/embed", "youtube-nocookie", "data-video-embed", "<iframe"):
            self.assertNotIn(marker, body)
        self.assertNotIn("recording.js", body)
        # The block sits above the recap's prose.
        self.assertLess(
            content.index("data-session-media"), content.index("Synthetic recap section")
        )
        pdf = self.client.get("/images/academy/slides/session-1.pdf")
        self.assertEqual(pdf.status_code, 200)
        self.assertEqual(pdf["Content-Type"], "application/pdf")

    def test_a_session_slides_address_moves_to_its_deck(self) -> None:
        # Answer engines cite /academy/sessions<slug>/slides/ (OpenAEO 2026-12-14).
        for path in (
            "/academy/sessions/recap/slides/",
            "/academy/sessions/recap/slides",
            "/academy/sessions/recap/slides.pdf",
        ):
            with self.subTest(path=path):
                moved = self.client.get(path)
                self.assertEqual(moved.status_code, 301)
                self.assertEqual(moved["Location"], "/images/academy/slides/session-1.pdf")
                self.assertEqual(moved["Cache-Control"], "public, max-age=300")
        self.assertEqual(self.client.get("/academy/sessions/nothing-here/slides/").status_code, 404)
        self.assertEqual(self.client.post("/academy/sessions/recap/slides/").status_code, 405)

    def test_a_session_slides_address_without_a_deck_moves_to_the_page(self) -> None:
        pages = fixture.pages_copy()
        del pages["sessions-recap"][0]["slides"]
        _clear_academy()
        fixture.publish(fixture.academy_tree(pages=pages))
        moved = self.client.get("/academy/sessions/recap/slides/")
        self.assertEqual(moved.status_code, 301)
        self.assertEqual(moved["Location"], "/academy/sessions/recap")

    def test_a_recap_with_a_recording_draws_a_click_to_play_frame(self) -> None:
        pages = fixture.pages_copy()
        pages["sessions-recap"][0]["recording"] = "https://youtu.be/AbCdEfGhI_1?si=x"
        _clear_academy()
        fixture.publish(fixture.academy_tree(pages=pages))
        body = self.client.get("/academy/sessions/recap").content.decode()
        media = body[body.index("data-session-media") :]
        media = media[: media.index("</section>")]
        self.assertIn(
            'data-video-embed="https://www.youtube-nocookie.com/embed/AbCdEfGhI_1?rel=0"', media
        )
        self.assertIn('href="https://www.youtube.com/watch?v=AbCdEfGhI_1"', media)
        self.assertIn('data-video-title="Watch Synthetic recap heading on YouTube"', media)
        self.assertIn("academy/recording.js", media)
        self.assertNotIn("Recording coming soon", media)
        # Nothing is embedded until the reader presses play.
        self.assertNotIn("<iframe", body)

    def test_an_article_without_recording_or_slides_has_no_media_block(self) -> None:
        pages = fixture.pages_copy()
        del pages["sessions-recap"][0]["slides"]
        _clear_academy()
        fixture.publish(fixture.academy_tree(pages=pages))
        body = self.client.get("/academy/sessions/recap").content.decode()
        self.assertNotIn("data-session-media", body)
        documents = [
            json.loads(match)
            for match in re.findall(r'<script type="application/ld\+json">(.*?)</script>', body)
        ]
        self.assertEqual(
            [document["@type"] for document in documents],
            ["Article", "BreadcrumbList", "Organization", "FAQPage"],
        )
        self.assertEqual(documents[3]["mainEntity"][0]["name"], "Synthetic recap question?")
        article = documents[0]
        self.assertEqual(article["headline"], "Synthetic recap heading")
        self.assertEqual(article["datePublished"], "2026-11-23")
        self.assertEqual(article["author"], {"@type": "Person", "name": "Synthetic Author"})
        self.assertEqual(article["url"], "https://datatalks.club/academy/sessions/recap")

    def test_an_undated_article_places_elements_and_names_its_languages(self) -> None:
        pages = fixture.pages_copy()
        guide = pages["guides-synthetic"][0]
        del guide["author"], guide["published"]
        guide["alternates"] = [
            {"lang": "de", "path": "/academy/bildungsgutschein"},
            {"lang": "x-default", "path": "/academy/guides/synthetic"},
        ]
        guide["join"] = {
            "heading": "Synthetic guide closing",
            "text": "Synthetic guide closing text.",
            "actions": [
                {"label": "Synthetic first", "href": "/academy/agentic-engineering#signup-hero"},
                {"label": "Synthetic second", "href": "/academy/ai-engineering#signup-hero"},
            ],
        }
        pages["guides-synthetic"] = (
            guide,
            "Synthetic guide body.\n\n"
            "```facts\nlabel: Synthetic facts\nitems:\n"
            "  - label: Start\n    value: April 2027\n"
            "  - label: Seats\n    value: 15\n```\n\n"
            "```cards\nitems:\n"
            "  - title: Synthetic card\n    body: '- synthetic card point'\n"
            "    link:\n      label: Synthetic card link\n"
            "      href: /academy/agentic-engineering/\n```\n\n"
            "```steps\nitems:\n  - Synthetic first step.\n"
            "  - title: Synthetic titled step\n    body: Synthetic step body.\n```\n\n"
            "```callout\nvariant: quiet\nbody: Synthetic [note](/academy/faq/).\n```\n",
        )
        _clear_academy()
        fixture.publish(fixture.academy_tree(pages=pages))
        body = self.client.get("/academy/guides/synthetic").content.decode()
        header = body[: body.index(READING_BAND)]
        content = body[body.index(READING_BAND) :]
        # No date line, no byline and no Article structured data without them.
        self.assertNotIn('class="mono-note article-meta"', header)
        self.assertNotIn('class="article-byline', header)
        self.assertNotIn('"@type":"Article"', body)
        # The language switch: the page unlinked, its alternate linked.
        switch = header[header.index('class="mono-note article-languages"') :]
        switch = switch[: switch.index("</p>")]
        self.assertIn('<span lang="en" aria-current="page">English</span>', switch)
        self.assertIn(
            '<a href="/academy/bildungsgutschein" hreflang="de" lang="de">Deutsch</a>', switch
        )
        self.assertLess(switch.index("Deutsch"), switch.index("English"))
        # ``x-default`` is a crawler's alternate, not a language to switch to.
        self.assertEqual(switch.count("<a "), 1)
        self.assertIn(
            '<link rel="alternate" hreflang="x-default" '
            'href="https://datatalks.club/academy/guides/synthetic">',
            body,
        )
        # Each fenced element is drawn by the site's component for it.
        self.assertIn(
            '<dl class="spec-strip prose-facts shell-breakout shell-breakout-cards" '
            'aria-label="Synthetic facts">',
            content,
        )
        self.assertIn('<dt class="mono-label">Seats</dt>', content)
        self.assertIn("<dd>15</dd>", content)
        self.assertIn("<h3>Synthetic card</h3>", content)
        self.assertIn("<li>synthetic card point</li>", content)
        self.assertIn('href="/academy/agentic-engineering"', content)
        self.assertIn('class="steps steps-count-2"', content)
        self.assertIn('<p class="steps-body">Synthetic first step.</p>', content)
        self.assertIn("Synthetic titled step</h4>", content)
        self.assertIn('<aside class="callout callout-quiet prose-callout">', content)
        self.assertIn('<a href="/academy/faq">note</a>', content)
        self.assertNotIn("```", body)
        # One action per program: the first primary, the rest secondary.
        closing = content[content.index('id="join-heading"') :]
        closing = closing[: closing.index("</section>")]
        self.assertEqual(closing.count("cta cta-primary"), 1)
        self.assertLess(closing.index("cta-primary"), closing.index("Synthetic first"))
        self.assertLess(closing.index("Synthetic first"), closing.index("cta-secondary"))
        self.assertIn("Synthetic second", closing)
        # The index lists it after the dated articles, without a date rail.
        index = self.client.get("/academy/guides").content.decode()
        self.assertLess(
            index.index('href="/academy/sessions/recap"'),
            index.index('href="/academy/guides/synthetic"'),
        )
        self.assertIn("archive-row-undated", index)
        home = self.client.get("/academy").content.decode()
        self.assertNotIn("Synthetic guide heading", home)

    def test_an_article_names_its_own_closing_action(self) -> None:
        body = self.client.get("/academy/guides/synthetic").content.decode()
        closing = body[body.index('id="join-heading"') :]
        closing = closing[: closing.index("</section>")]
        self.assertIn('href="/academy/ai-engineering#signup-hero"', closing)
        self.assertIn("Synthetic guide action", closing)
        self.assertNotIn('id="faq-heading"', body)

    def test_the_articles_index_lists_recaps_and_home_guides_omit_them(self) -> None:
        index = self.client.get("/academy/guides").content.decode()
        self.assertIn("Synthetic articles index", index)
        self.assertLess(
            index.index('href="/academy/guides/synthetic"'),
            index.index('href="/academy/sessions/recap"'),
        )
        self.assertEqual(index.count('<article class="archive-row'), 2)
        home = self.client.get("/academy").content.decode()
        articles = home[home.index('id="articles"') :]
        articles = articles[: articles.index("</section>")]
        self.assertIn('href="/academy/guides">Synthetic all articles →</a>', articles)
        self.assertIn("Synthetic guide heading", articles)
        self.assertNotIn("Synthetic recap heading", articles)

    def test_german_and_english_guides_declare_each_other(self) -> None:
        guide = self.client.get("/academy/bildungsgutschein").content.decode()
        self.assertIn(
            '<link rel="alternate" hreflang="de" href="https://datatalks.club/academy/bildungsgutschein">',
            guide,
        )
        self.assertIn(
            '<link rel="alternate" hreflang="en" href="https://datatalks.club/academy/guides/synthetic">',
            guide,
        )
        self.assertIn(
            '<link rel="alternate" hreflang="x-default" '
            'href="https://datatalks.club/academy/guides/synthetic">',
            guide,
        )

    def test_a_session_links_its_recap_and_the_faq_closes_on_the_waitlist(self) -> None:
        sessions = self.client.get("/academy/sessions").content.decode()
        cards = sessions.split('class="list-row academy-session"')[1:]
        self.assertIn('href="/academy/sessions/recap">Synthetic recap</a>', cards[0])
        self.assertNotIn('class="academy-session-recap"', cards[1] + cards[2])
        faq = self.client.get("/academy/faq").content.decode()
        closing = faq[faq.index('id="join-heading"') :]
        closing = closing[: closing.index("</section>")]
        self.assertIn("Synthetic FAQ closing text.", closing)
        self.assertIn('href="/academy#signup-hero"', closing)

    def test_the_optional_copy_draws_nothing_when_absent(self) -> None:
        pages = fixture.pages_copy()
        del pages["index"][0]["funding"]
        del pages["bildungsgutschein"][0]["english"]
        del pages["faq"][0]["join"]
        del pages["sessions-recap"][0]["related"]
        del pages["sessions-recap"][0]["faq"]
        for program in ("agentic-engineering", "ai-engineering"):
            for key in ("related", "overview"):
                del pages[program][0][key]
        del pages["sessions"][0]["sessions"][0]["recap"]
        shared = {
            key: value
            for key, value in fixture.SHARED.items()
            if key
            not in {
                "header",
                "sticky",
                "contact",
                "other_track",
                "confirm_notice",
                "funding",
                "interviews",
                "schedule",
            }
        }
        _clear_academy()
        fixture.publish(fixture.academy_tree(pages=pages, shared=shared))
        for path in ALL_PAGES:
            with self.subTest(path=path):
                body = self.client.get(path).content.decode()
                self.assertEqual(self.client.get(path).status_code, 200)
                for marker in (
                    'id="funding"',
                    'id="funding-heading"',
                    "data-academy-sticky",
                    "data-confirm-notice",
                    'class="callout callout-info academy-english"',
                    'class="academy-contact"',
                    'class="academy-other-track"',
                    'class="academy-session-recap"',
                    'id="related-heading"',
                    'id="overview-heading"',
                    'id="interviews-heading"',
                    'id="schedule"',
                ):
                    self.assertNotIn(marker, body)
        self.assertNotIn('id="join-heading"', self.client.get("/academy/faq").content.decode())

    def test_canonical_open_graph_and_language(self) -> None:
        response = self.client.get("/academy/agentic-engineering")
        self.assertContains(
            response,
            '<link rel="canonical" href="https://datatalks.club/academy/agentic-engineering">',
            html=False,
        )
        self.assertContains(response, "<title>")
        self.assertContains(response, "Agentic Engineering synthetic title")
        self.assertContains(response, '<meta property="og:site_name" content="Synthetic Academy">')
        self.assertContains(
            response,
            '<meta property="og:url" content="https://datatalks.club/academy/agentic-engineering">',
        )
        self.assertContains(
            response,
            '<meta property="og:image" content="https://datatalks.club/images/academy/og/agentic-engineering.png">',
        )
        self.assertContains(response, '<html lang="en"')
        german = self.client.get("/academy/bildungsgutschein")
        self.assertContains(german, '<html lang="de"')
        self.assertContains(
            german,
            '<link rel="alternate" hreflang="de" href="https://datatalks.club/academy/bildungsgutschein">',
        )
        self.assertContains(self.client.get("/academy/impressum"), '<html lang="de"')
        self.assertContains(
            self.client.get("/academy/confirm"), '<meta name="robots" content="noindex">'
        )
        self.assertNotContains(self.client.get("/academy/faq"), 'content="noindex"')

    def _documents(self, path: str) -> list[dict]:
        body = self.client.get(path).content.decode()
        return [
            json.loads(match)
            for match in re.findall(
                r'<script type="application/ld\+json">(.*?)</script>', body, re.DOTALL
            )
        ]

    def test_structured_data_follows_the_content(self) -> None:
        documents = self._documents("/academy/ai-engineering")
        kinds = [document["@type"] for document in documents]
        self.assertEqual(
            kinds,
            ["EducationalOrganization", "Course", "BreadcrumbList", "Organization", "FAQPage"],
        )
        course = documents[1]
        instance = course["hasCourseInstance"][0]
        self.assertEqual(instance["courseWorkload"], "Synthetic weekdays, 13 weeks")
        self.assertEqual(instance["startDate"], "2027-04")
        self.assertEqual(
            instance["instructor"], {"@id": "https://datatalks.club/people/alexeygrigorev.html"}
        )
        self.assertEqual(course["provider"], {"@id": "https://datatalks.club/#organization"})
        self.assertNotIn("offers", course)
        answers = [item["acceptedAnswer"]["text"] for item in documents[4]["mainEntity"]]
        # Markdown links read as their label; a missing answer is the prerequisites.
        self.assertEqual(
            answers, ["See the privacy notice.", "AI Engineering synthetic prerequisites."]
        )
        sessions = self.client.get("/academy/sessions").content.decode()
        self.assertEqual(sessions.count('"@type":"Event"'), 3)
        self.assertIn('"startDate":"2026-11-21T17:00:00+01:00"', sessions)

    def test_every_trailed_page_publishes_the_trail_it_draws(self) -> None:
        for path in ALL_PAGES:
            with self.subTest(path=path):
                trails = [
                    document
                    for document in self._documents(path)
                    if document.get("@type") == "BreadcrumbList"
                ]
                if path in {"/academy", "/academy/confirm"}:
                    self.assertEqual(trails, [])
                    continue
                self.assertEqual(len(trails), 1)
                items = trails[0]["itemListElement"]
                self.assertEqual(
                    [item["position"] for item in items], list(range(1, len(items) + 1))
                )
                self.assertEqual(
                    [item["item"] for item in items[:2]],
                    ["https://datatalks.club/", "https://datatalks.club/academy"],
                )
                self.assertEqual(items[-1]["item"], f"https://datatalks.club{path}")
        recap = self._documents("/academy/sessions/recap")
        trail = next(item for item in recap if item.get("@type") == "BreadcrumbList")
        self.assertEqual(
            [item["item"] for item in trail["itemListElement"]],
            [
                "https://datatalks.club/",
                "https://datatalks.club/academy",
                "https://datatalks.club/academy/sessions",
                "https://datatalks.club/academy/sessions/recap",
            ],
        )

    def test_the_home_lists_the_courses_in_the_order_its_content_names(self) -> None:
        documents = self._documents("/academy")
        kinds = [document["@type"] for document in documents]
        self.assertEqual(kinds, ["EducationalOrganization", "ItemList", "Organization", "FAQPage"])
        elements = documents[1]["itemListElement"]
        self.assertEqual(
            [(item["position"], item["name"], item["url"]) for item in elements],
            [
                (1, "AI Engineering", "https://datatalks.club/academy/ai-engineering"),
                (2, "Agentic Engineering", "https://datatalks.club/academy/agentic-engineering"),
            ],
        )
        self.assertEqual(
            elements[0]["item"],
            {
                "@type": "Course",
                "name": "AI Engineering",
                "description": "AI Engineering synthetic lead.",
                "url": "https://datatalks.club/academy/ai-engineering",
                "provider": {"@id": "https://datatalks.club/#organization"},
            },
        )

    def test_the_entity_ids_and_same_as_are_identical_on_every_page(self) -> None:
        club = academy = None
        for path in ("/academy", "/academy/ai-engineering", "/academy/agentic-engineering"):
            with self.subTest(path=path):
                nodes = {item["@type"]: item for item in self._documents(path)}
                self.assertEqual(
                    nodes["Organization"]["@id"], "https://datatalks.club/#organization"
                )
                self.assertEqual(
                    nodes["Organization"]["sameAs"],
                    [
                        "https://x.com/DataTalksClub",
                        "https://www.linkedin.com/company/datatalks-club/",
                        "https://www.youtube.com/@DataTalksClub",
                        "https://github.com/DataTalksClub",
                        "https://www.instagram.com/datatalksclub/",
                        "https://www.tiktok.com/@datatalksclub",
                        "https://bsky.app/profile/datatalksclub.bsky.social",
                        "https://mastodon.social/@datatalksclub",
                        "https://www.meetup.com/berlin-datatalks-club/",
                        "https://datatalks.club/slack.html",
                    ],
                )
                edu = nodes["EducationalOrganization"]
                self.assertEqual(edu["@id"], "https://datatalks.club/academy#organization")
                self.assertEqual(edu["url"], "https://datatalks.club/academy")
                self.assertEqual(
                    edu["parentOrganization"], {"@id": "https://datatalks.club/#organization"}
                )
                self.assertNotIn("sameAs", edu)
                club = club or nodes["Organization"]
                academy = academy or edu
                self.assertEqual(nodes["Organization"], club)
                self.assertEqual(edu, academy)
                for text in (json.dumps(list(nodes.values())),):
                    for banned in ("Offer", "price", "wikidata"):
                        self.assertNotIn(banned, text)

    def test_the_german_guide_draws_and_publishes_its_questions(self) -> None:
        body = self.client.get("/academy/bildungsgutschein").content.decode()
        self.assertIn('<h2 id="faq-heading">Synthetische Fragen</h2>', body)
        self.assertIn('<h3 class="faq-list-question">Synthetische Frage eins?</h3>', body)
        self.assertIn('<details class="faq-list-item"', body)
        self.assertLess(body.index('id="faq-heading"'), body.index('id="join-heading"'))
        documents = self._documents("/academy/bildungsgutschein")
        faq = next(item for item in documents if item.get("@type") == "FAQPage")
        self.assertEqual(
            [(item["name"], item["acceptedAnswer"]["text"]) for item in faq["mainEntity"]],
            [
                ("Synthetische Frage eins?", "Synthetische Antwort eins."),
                ("Synthetische Frage zwei?", "Siehe die Fragen."),
            ],
        )

    def test_copy_is_the_synced_content(self) -> None:
        home = self.client.get("/academy")
        for text in (
            "Synthetic home headline",
            "Synthetic home lead.",
            "Agentic Engineering highlight 1.",
            "Agentic Engineering highlight 3.",
            "Synthetic instructor line.",
            "Synthetic home sessions",
            "Synthetic session 1, a talk",
            "Synthetic FAQ question?",
        ):
            self.assertContains(home, text)
        # The card shows the program's own highlights, not picked outcomes.
        self.assertNotContains(home, "Agentic Engineering outcome 1.")
        # The whole card is the link: the program name is its one anchor,
        # with no separate button.
        self.assertContains(
            home,
            '<a href="/academy/agentic-engineering">Agentic Engineering</a>',
            html=True,
        )
        self.assertNotContains(home, "Read about Agentic Engineering")
        program = self.client.get("/academy/agentic-engineering")
        for text in (
            "Agentic Engineering synthetic first fit.",
            "Synthetic shared fit.",
            "Agentic Engineering module three.",
            "Agentic Engineering synthetic overview paragraph.",
            "Agentic Engineering synthetic outcomes intro.",
            "Agentic Engineering capstone.",
            "Synthetic drills.",
            "Synthetic schedule text.",
            "Agentic Engineering synthetic related",
            '<a href="https://example.invalid/courses">synthetic courses</a>',
            '<a href="/academy/privacy">privacy notice</a>',
            "Synthetic other track?",
            'href="/academy/ai-engineering"',
        ):
            self.assertContains(program, text, html=False)
        self.assertContains(self.client.get("/academy/impressum"), "Synthetische Straße 1<br>")
        self.assertContains(self.client.get("/academy/privacy"), "<code>utm_*</code>")

    def test_the_job_market_block_draws_its_figures_and_materials(self) -> None:
        market = fixture.MARKET
        body = self.client.get("/academy/ai-engineering").content.decode()
        self.assertEqual(body.count('id="job-market"'), 1)
        block = body[body.index('id="job-market"') :]
        block = block[: block.index('id="outcomes"')]
        # After the overview, before the outcomes, in the same band.
        self.assertLess(body.index('id="overview"'), body.index('id="job-market"'))
        for text in (
            market["heading"],
            market["intro"],
            market["chart"]["heading"],
            market["chart"]["note"],
            market["skills"]["heading"],
            market["source"],
            market["materials"]["heading"],
        ):
            self.assertIn(text, block)
        for stat in market["stats"]:
            self.assertIn(f"<dd>{stat['value']}</dd>", block)
            self.assertIn(stat["label"], block)
        # The chart: one list item per snapshot, sized by its share of the largest.
        self.assertEqual(block.count('<li style="--share: '), 3)
        for share, value, label in (
            ("33.3", "500", "4 Feb"),
            ("66.7", "1,000", "27 Mar"),
            ("100.0", "1,500", "6 Nov"),
        ):
            self.assertIn(f'<li style="--share: {share}">', block)
            self.assertIn(f'<span class="academy-chart-bar-value">{value}</span>', block)
            self.assertIn(f'<span class="academy-chart-bar-label">{label}</span>', block)
        self.assertNotIn("<img", block)
        self.assertIn("<strong>71.6%</strong>", block)
        item = market["materials"]["items"][0]
        self.assertIn(
            f'href="{item["href"]}" target="_blank" rel="noopener">{item["label"]}', block
        )
        self.assertIn(item["title"], block)
        self.assertIn(item["text"], block)

    def test_the_program_hero_draws_its_funding_sentence(self) -> None:
        body = self.client.get("/academy/ai-engineering").content.decode()
        hero = body[body.index('id="academy-heading"') : body.index('id="facts"')]
        self.assertEqual(hero.count(fixture.HERO_FUNDING), 1)
        # Under the lede, over the waitlist action.
        self.assertLess(hero.index("academy-lede"), hero.index(fixture.HERO_FUNDING))
        self.assertLess(hero.index(fixture.HERO_FUNDING), hero.index("academy-actions"))
        # A program whose copy has no such sentence draws no empty note.
        other = self.client.get("/academy/agentic-engineering").content.decode()
        other = other[other.index('id="academy-heading"') : other.index('id="facts"')]
        self.assertNotIn("academy-note", other)

    def test_a_program_without_a_market_block_draws_none(self) -> None:
        body = self.client.get("/academy/agentic-engineering").content.decode()
        self.assertNotIn('id="job-market"', body)
        self.assertNotIn("academy-chart-bars", body.split("</style>")[-1])

    def test_the_syllabus_reads_week_by_week(self) -> None:
        body = self.client.get("/academy/agentic-engineering").content.decode()
        syllabus = body[body.index('id="syllabus-heading"') :]
        syllabus = syllabus[: syllabus.index("</section>")]
        # Weeks 1 and 2; the two modules taught in week 2 share one row, even
        # across the phase boundary only the first row names the week.
        self.assertEqual(syllabus.count("Synthetic week 1"), 1)
        self.assertEqual(syllabus.count("Synthetic week 2"), 2)
        self.assertNotIn("Weeks 1 to 2", body)
        project = body[body.index('id="project-heading"') :]
        project = project[: project.index("</section>")]
        self.assertIn("Synthetic week 3", project)
        self.assertIn("Agentic Engineering synthetic project.", project)
        interviews = body[body.index('id="interviews-heading"') :]
        interviews = interviews[: interviews.index("</section>")]
        self.assertIn("Synthetic week 4", interviews)
        self.assertIn("Synthetic week 5", interviews)

    def test_a_past_session_links_its_recap_and_is_no_longer_offered(self) -> None:
        paths = _session_events()
        after = datetime(2026, 11, 22, 12, tzinfo=UTC)
        with mock.patch("academy.presentation.timezone.now", return_value=after):
            body = self.client.get("/academy/sessions").content.decode()
        header = body[: body.index("content-page-content")]
        self.assertIn('href="/academy/sessions/recap">Synthetic recap</a>', header)
        register = body[body.index('id="register"') :]
        register = register[: register.index("</section>")]
        self.assertNotIn(paths[1], register)
        self.assertIn(paths[3], register)

    @mock.patch("academy.presentation.timezone.now", return_value=BEFORE_SESSIONS)
    def test_forms_carry_the_backend_contract(self, _now: mock.Mock) -> None:
        home = self.client.get("/academy").content.decode()
        self.assertEqual(home.count("data-academy-signup"), 1)
        self.assertIn(f'data-api="{API}"', home)
        self.assertIn('data-consent-version="2026-11-13.v1"', home)
        self.assertIn('name="program"', home)
        self.assertIn(
            '<option value="agentic-engineering" data-survey-option="A. Agentic Engineering">', home
        )
        for name in ('name="name"', 'name="payment_plan"', 'name="email"', 'name="website"'):
            self.assertIn(name, home)
        program = self.client.get("/academy/ai-engineering").content.decode()
        self.assertEqual(program.count("data-academy-signup"), 1)
        self.assertIn('data-track="ai-engineering"', program)
        sessions = self.client.get("/academy/sessions").content.decode()
        # The free sessions register on their event pages, not through the backend.
        for name in ('name="sessions"', 'name="track_interest"', 'data-form-kind="main"'):
            self.assertNotIn(name, sessions)
        materials = self.client.get("/academy/sessions/materials?session=1").content.decode()
        self.assertIn('data-form-kind="qr"', materials)
        self.assertIn('data-session-ids="session-1 session-2 session-3"', materials)
        self.assertNotIn('name="sessions"', materials)

    @override_settings(
        ALLOWED_HOSTS=["datatalks.club", "dev.datatalks.club"],
        NOINDEX=True,
        APEX_CUTOVER_ENABLED=True,
    )
    def test_the_apex_indexes_every_sitemap_page_and_nothing_private(self) -> None:
        """Production regression (2026-12-06): every Academy page was ``private,
        no-store``, so the apex kept ``X-Robots-Tag: noindex`` on all of them."""

        def get(path: str, host: str = "datatalks.club"):
            return self.client.get(path, HTTP_HOST=host, secure=True)

        for path in (*SITEMAP_PAGES, "/academy/sitemap.xml"):
            with self.subTest(path=path):
                response = get(path)
                self.assertEqual(response.status_code, 200)
                self.assertNotIn("X-Robots-Tag", response)
                cache_control = response.get("Cache-Control", "")
                self.assertNotIn("private", cache_control)
                if path != "/academy/sitemap.xml":
                    self.assertIn("public", cache_control)
                self.assertEqual(response["X-Content-Type-Options"], "nosniff")
                self.assertFalse(response.cookies)
        for path in (
            "/academy/confirm",
            "/academy/confirm?token=opaque-test-token",
            "/academy/sessions/materials?session=1",
            # A campaign link is served, never shared: its canonical is the clean page.
            "/academy?utm_source=newsletter",
        ):
            with self.subTest(path=path):
                response = get(path)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response["X-Robots-Tag"], "noindex, nofollow")
                self.assertIn("no-store", response["Cache-Control"])
        # Off the apex nothing is indexable.
        self.assertEqual(get("/academy", "dev.datatalks.club")["X-Robots-Tag"], "noindex, nofollow")

    def test_headers_methods_and_token_privacy(self) -> None:
        response = self.client.get("/academy/confirm?token=opaque-test-token")
        self.assertIn("no-store", response["Cache-Control"])
        self.assertIn("private", response["Cache-Control"])
        materials = self.client.get("/academy/sessions/materials?session=1")
        self.assertIn("private", materials["Cache-Control"])
        self.assertNotContains(response, "opaque-test-token")
        # The forms post to this site, so the site's own policy is the whole policy.
        connect = response["Content-Security-Policy"].split("connect-src ")[1].split(";")[0].split()
        self.assertEqual(connect[0], "'self'")
        self.assertFalse(any("on.aws" in source or "lambda" in source for source in connect))
        self.assertEqual(self.client.head("/academy").content, b"")
        self.assertEqual(self.client.post("/academy").status_code, 405)
        self.assertEqual(self.client.post("/academy/confirm").status_code, 405)
        self.assertEqual(self.client.get("/academy/unknown").status_code, 404)
        self.assertEqual(self.client.get("/academy/sessions/unknown.ics").status_code, 404)
        self.assertEqual(resolve("/academy").app_name, "academy")

    @override_settings(ALLOWED_HOSTS=["datatalks.club"])
    def test_analytics_follow_the_shared_consent_and_skip_tokens(self) -> None:
        from core.source_policy import umami_public_path

        for path in SITEMAP_PAGES:
            self.assertTrue(umami_public_path(path), path)
        self.assertFalse(umami_public_path("/academy/confirm"))
        self.assertTrue(umami_public_path("/academy/guides/synthetic-guide"))
        home = self.client.get("/academy", HTTP_HOST="datatalks.club")
        self.assertContains(home, 'data-umami-page-path="/academy"')
        confirm = self.client.get(
            "/academy/confirm?token=opaque-test-token", HTTP_HOST="datatalks.club"
        )
        self.assertNotContains(confirm, "data-umami-script-url")
        self.assertNotContains(confirm, "opaque-test-token")

    def test_sitemap_and_its_mirror(self) -> None:
        response = self.client.get("/academy/sitemap.xml")
        self.assertEqual(response["Content-Type"], "application/xml; charset=utf-8")
        locations = re.findall(r"<loc>(.*?)</loc>", response.content.decode())
        # The pages, then every program's public overview in both languages;
        # the syllabus by email has no address and is never listed.
        self.assertEqual(
            locations,
            [f"https://datatalks.club{path}" for path in (*SITEMAP_PAGES, *OVERVIEW_PDFS)],
        )
        self.assertNotIn("syllabus", response.content.decode())
        self.assertEqual(self.client.get("/sitemaps/academy.xml").content, response.content)
        # Every page and overview PDF carries its synced row's last change
        # (intake a76a3764).
        entries = re.findall(
            r"<url><loc>([^<]+)</loc>(?:<lastmod>([^<]+)</lastmod>)?</url>",
            response.content.decode(),
        )
        self.assertEqual(len(entries), len(locations))
        for location, lastmod in entries:
            with self.subTest(location=location):
                self.assertRegex(lastmod, r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+00:00$")

    def test_calendars_and_the_historical_redirect(self) -> None:
        one = self.client.get("/academy/sessions/session-2.ics")
        self.assertEqual(one["Content-Type"], "text/calendar; charset=utf-8")
        text = one.content.decode()
        self.assertTrue(
            text.startswith("BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//Synthetic//Series//EN")
        )
        self.assertIn("UID:session-2@series.example.invalid\r\n", text)
        self.assertIn("DTSTART:20261122T160000Z\r\n", text)
        self.assertIn("SUMMARY:Synthetic Series #2: Synthetic session 2\\, a talk\r\n", text)
        self.assertEqual(text.count("BEGIN:VEVENT"), 1)
        everything = self.client.get("/academy/sessions/synthetic-series.ics").content.decode()
        self.assertEqual(everything.count("BEGIN:VEVENT"), 3)
        # Public files: no Zoom link, the sessions page until an event exists,
        # then each session's own event page.
        self.assertNotIn("zoom", everything.lower())
        self.assertIn("URL:https://datatalks.club/academy/sessions\r\n", text)
        paths = _session_events()
        linked = self.client.get("/academy/sessions/session-2.ics").content.decode()
        self.assertIn(f"URL:https://datatalks.club{paths[2]}\r\n", linked.replace("\r\n ", ""))
        redirect = self.client.get("/academy/layoff-proof?utm_source=x&utm_content=b")
        self.assertEqual(redirect.status_code, 301)
        self.assertEqual(redirect["Location"], "/academy/sessions?utm_source=x&utm_content=b")
        moved = self.client.get("/academy/ai-courses-germany")
        self.assertEqual(moved.status_code, 301)
        self.assertEqual(
            moved["Location"], "/academy/guides/ai-bootcamps-germany-experienced-developers"
        )

    def test_the_retired_build_images_move_permanently(self) -> None:
        moved = (
            "og/home.png",
            "og/agentic-engineering.png",
            "og/ai-engineering.png",
            "og/sessions.png",
            "qr/session-1.png",
            "qr/session-1.svg",
            "qr/session-2.png",
            "qr/session-2.svg",
            "qr/session-3.png",
            "qr/session-3.svg",
        )
        for name in moved:
            with self.subTest(name=name):
                response = self.client.get(f"/academy/{name}")
                self.assertEqual(response.status_code, 301)
                self.assertEqual(response["Location"], f"/images/academy/{name}")
        for name in ("og/other.png", "qr/session-4.png", "og/home.svg", "qr/session-1.jpg"):
            with self.subTest(name=name):
                self.assertEqual(self.client.get(f"/academy/{name}").status_code, 404)
        self.assertEqual(self.client.head("/academy/og/home.png").status_code, 301)
        self.assertEqual(self.client.post("/academy/og/home.png").status_code, 405)

    def test_materials_need_the_sessions_page(self) -> None:
        SyncedDocument.objects.filter(
            content_kind="academy_page", stable_key="/academy/sessions"
        ).delete()
        self.assertEqual(self.client.get("/academy/sessions/materials").status_code, 404)


class CalendarFormatTests(SimpleTestCase):
    def test_text_escaping_and_folding_follow_rfc_5545(self) -> None:
        page = fixture.PAGES["sessions"][0]
        session = {**page["sessions"][0], "title": "Ä long title; with, commas " + "x" * 80}
        text = calendar_for(page, [session], fallback="https://datatalks.club/academy/sessions/")
        lines = text.split("\r\n")
        self.assertTrue(text.endswith("END:VCALENDAR\r\n"))
        for line in lines:
            self.assertLessEqual(len(line.encode()), 75)
        unfolded = text.replace("\r\n ", "")
        self.assertIn("SUMMARY:Synthetic Series #1: Ä long title; with\\, commas", unfolded)
        self.assertIn(
            "https://datatalks.club/academy/sessions/\\n\\n"
            "Synthetic calendar note\\, with a comma.",
            unfolded,
        )
        # The file is public: it never carries the meeting link.
        self.assertNotIn("zoom", unfolded.lower())

    def test_a_moved_session_carries_its_sequence(self) -> None:
        page = fixture.PAGES["sessions"][0]
        first, moved = page["sessions"][0], {**page["sessions"][2], "sequence": 1}
        text = calendar_for(page, [first, moved], fallback="https://datatalks.club/academy/")
        self.assertEqual(text.count("SEQUENCE:"), 1)
        self.assertIn(
            f"UID:{moved['id']}@series.example.invalid\r\nDTSTAMP:{page['calendar']['stamp']}"
            f"\r\nDTSTART:{moved['starts'].replace('-', '').replace(':', '')}"
            f"\r\nDTEND:{moved['ends'].replace('-', '').replace(':', '')}\r\nSEQUENCE:1\r\n",
            text,
        )


class AcademyParserTests(TestCase):
    def setUp(self) -> None:
        _clear_academy()
        self.source = fixture.editorial_source()

    def discover(self, tree: dict[str, bytes], kind: str = "academy_page"):
        with ImmutableCheckout(fixture.write_tree(tree), commit_sha="b" * 40) as checkout:
            return get_parser(kind).discover(checkout, self.source)

    def test_the_retired_form_copy_and_zoom_links_may_leave_the_content(self) -> None:
        """The content repository drops the retired registration form's copy,
        the backend's "unconfigured" state and the public Zoom links."""

        pages = fixture.pages_copy()
        sessions = pages["sessions"][0]
        sessions["hero"].pop("under_button")
        sessions.pop("rsvp_published")
        sessions["calendar"].pop("zoom_label")
        for session in sessions["sessions"]:
            session.pop("zoom_url")
        keep = {
            "email_label",
            "email_placeholder",
            "email_error",
            "name_label",
            "status_label",
            "statuses",
            "optin_label",
            "privacy_label",
        }
        sessions["form"] = {key: value for key, value in sessions["form"].items() if key in keep}
        for name in ("unconfigured_title", "unconfigured_message"):
            pages["confirm"][0]["states"].pop(name)
        items = self.discover(fixture.academy_tree(pages=pages))
        self.assertEqual([item.key for item in items], sorted(ALL_PAGES))

    def test_pages_and_shared_copy_publish_at_their_paths(self) -> None:
        items = self.discover(fixture.academy_tree())
        self.assertEqual([item.key for item in items], sorted(ALL_PAGES))
        record = next(item for item in items if item.key == "/academy").data["record"]
        self.assertEqual(record["layout"], "home")
        self.assertEqual(record["og_image"], "/images/academy/og/home.png")
        self.assertEqual(record["provenance"]["repository"], "DataTalksClub/content")
        shared = self.discover(fixture.academy_tree(), "academy_shared")
        self.assertEqual([item.key for item in shared], ["shared"])
        media = [item.key for item in self.discover(fixture.academy_tree(), "media")]
        self.assertIn("images/academy/og/home.png", media)
        self.assertIn("images/academy/qr/session-1.svg", media)
        recap = next(item for item in items if item.key == "/academy/sessions/recap")
        self.assertIsNone(recap.data["record"]["video"])

    def test_a_youtube_recording_records_its_video(self) -> None:
        for link in (
            "https://www.youtube.com/watch?v=AbCdEfGhI_1&t=30",
            "https://youtu.be/AbCdEfGhI_1",
            "https://m.youtube.com/live/AbCdEfGhI_1",
        ):
            with self.subTest(link=link):
                pages = fixture.pages_copy()
                pages["sessions-recap"][0]["recording"] = link
                items = self.discover(fixture.academy_tree(pages=pages))
                recap = next(i for i in items if i.key == "/academy/sessions/recap")
                record = recap.data["record"]
                self.assertEqual(record["data"]["recording"], link)
                self.assertEqual(record["video"]["id"], "AbCdEfGhI_1")

    def test_only_the_academy_tree_publishes_pdf_media(self) -> None:
        media = {
            item.key: item.data["record"]["content_type"]
            for item in self.discover(fixture.academy_tree(), "media")
        }
        self.assertEqual(media["images/academy/slides/session-1.pdf"], "application/pdf")
        for tree in (
            {"images/posts/deck.pdf": fixture.PDF},
            {"images/academy/slides/forged.pdf": b"<html>not a pdf</html>"},
        ):
            with self.subTest(tree=list(tree)), self.assertRaises(ContentParserError):
                self.discover(tree, "media")

    def test_a_repository_without_academy_publishes_nothing(self) -> None:
        self.assertEqual(self.discover({"slack.yaml": b"title: x\n"}), [])
        self.assertEqual(self.discover({"slack.yaml": b"title: x\n"}, "academy_shared"), [])

    def test_invalid_pages_are_refused(self) -> None:
        cases = {
            "unknown layout": lambda pages: pages["faq"][0].update(layout="landing"),
            "unknown field": lambda pages: pages["faq"][0].update(extra="x"),
            "missing field": lambda pages: pages["faq"][0].pop("lead"),
            "missing image": lambda pages: pages["index"][0].update(
                og_image="images/academy/none.png"
            ),
            "outside path": lambda pages: pages["faq"][0].update(path="/faq/"),
            "unsafe link": lambda pages: pages["index"][0]["hero"]["links"][0].update(
                href="javascript:x"
            ),
            "protocol-relative link": lambda pages: pages["index"][0]["hero"]["links"][0].update(
                href="//evil.example/"
            ),
            "Academy path that does not exist": lambda pages: pages["index"][0]["hero"]["links"][
                0
            ].update(href="/academy/a/b/c/d/"),
            "program path": lambda pages: pages["ai-engineering"][0].update(path="/academy/other/"),
            "unknown course in the list": lambda pages: pages["index"][0]["schema"].update(
                courses=["ai-engineering", "data-engineering"]
            ),
            "course listed twice": lambda pages: pages["index"][0]["schema"].update(
                courses=["ai-engineering", "ai-engineering"]
            ),
            "unknown alternate language": lambda pages: pages["bildungsgutschein"][0]["alternates"][
                1
            ].update(lang="fr"),
            "page in the default language": lambda pages: pages["faq"][0].update(lang="x-default"),
            "body on a structured page": lambda pages: pages.update(faq=(pages["faq"][0], "Body")),
            "duplicate session": lambda pages: pages["sessions"][0]["sessions"][1].update(
                id="session-1"
            ),
            "article without a body": lambda pages: pages.update(
                {"sessions-recap": (pages["sessions-recap"][0], "")}
            ),
            "article date": lambda pages: pages["sessions-recap"][0].update(published="2026-02-30"),
            "article date shape": lambda pages: pages["sessions-recap"][0].update(
                published="23 Nov 2026"
            ),
            "article without its closing": lambda pages: pages["sessions-recap"][0].pop("join"),
            "unsafe recap link": lambda pages: pages["sessions"][0]["sessions"][0]["recap"].update(
                href="javascript:x"
            ),
            "weeks on the page beside its file": lambda pages: pages["ai-engineering"][0].update(
                syllabus=[]
            ),
            "unsafe closing link": lambda pages: pages["guides-synthetic"][0]["join"].update(
                href="javascript:x"
            ),
            "alternate outside the Academy": lambda pages: pages["bildungsgutschein"][0][
                "alternates"
            ][0].update(path="/blog/"),
            "articles index field": lambda pages: pages["guides"][0].update(items=[]),
            "recording off YouTube": lambda pages: pages["sessions-recap"][0].update(
                recording="https://vimeo.com/123456789"
            ),
            "recording over http": lambda pages: pages["sessions-recap"][0].update(
                recording="http://www.youtube.com/watch?v=AbCdEfGhI_1"
            ),
            "recording without a video": lambda pages: pages["sessions-recap"][0].update(
                recording="https://www.youtube.com/@somechannel"
            ),
            "recording look-alike host": lambda pages: pages["sessions-recap"][0].update(
                recording="https://youtube.com.example.invalid/watch?v=AbCdEfGhI_1"
            ),
            "slides not a PDF": lambda pages: pages["sessions-recap"][0].update(
                slides="images/academy/og/home.png"
            ),
            "slides missing": lambda pages: pages["sessions-recap"][0].update(
                slides="images/academy/slides/none.pdf"
            ),
            "image that is a PDF": lambda pages: pages["faq"][0].update(
                og_image="images/academy/slides/session-1.pdf"
            ),
            "recording on a guide": lambda pages: pages["faq"][0].update(
                recording="https://youtu.be/AbCdEfGhI_1"
            ),
        }
        for name, change in cases.items():
            with self.subTest(case=name):
                pages = fixture.pages_copy()
                change(pages)
                with self.assertRaises(ContentParserError):
                    self.discover(fixture.academy_tree(pages=pages))

    def test_invalid_program_files_are_refused(self) -> None:
        """A program's weeks come from its own file, checked against its page."""

        cases = {
            "syllabus not from week 1": lambda files: files["ai-engineering"]["syllabus"][0][
                "modules"
            ][0].update(week=2),
            "skipped week": lambda files: files["ai-engineering"]["capstone"]["modules"][0].update(
                week=5
            ),
            "week missing": lambda files: files["ai-engineering"]["syllabus"][0]["modules"][0].pop(
                "week"
            ),
            "file names another program": lambda files: files["ai-engineering"].update(
                program="agentic-engineering"
            ),
            "overview without the week count": lambda files: files["ai-engineering"][
                "overview"
            ].update(en="# AI Engineering\n\nNo weeks here."),
            "German outcomes fall behind the page": lambda files: files["ai-engineering"][
                "de"
            ].update(outcomes=[]),
            "German highlights fall behind the page": lambda files: files["ai-engineering"][
                "de"
            ].update(highlights=[]),
            "unknown field": lambda files: files["ai-engineering"].update(extra="x"),
            "date shape": lambda files: files["ai-engineering"].update(last_updated="28 Nov 2026"),
            "missing file": lambda files: files.pop("ai-engineering"),
        }
        for name, change in cases.items():
            with self.subTest(case=name):
                files = fixture.syllabus_files_copy()
                change(files)
                with self.assertRaises(ContentParserError):
                    self.discover(fixture.academy_tree(syllabus_files=files))

    def test_shared_interview_weeks_must_run_on(self) -> None:
        shared = json.loads(json.dumps(fixture.SHARED))
        shared["interviews"]["modules"][1]["week"] = 7
        with self.assertRaises(ContentParserError):
            self.discover(fixture.academy_tree(shared=shared), "academy_shared")

    def test_pages_without_the_shared_copy_are_refused(self) -> None:
        tree = fixture.academy_tree()
        del tree["academy/shared.yaml"]
        with self.assertRaises(ContentParserError):
            self.discover(tree)

    def test_upsert_is_idempotent(self) -> None:
        tree = fixture.academy_tree()
        for expected in ("created", "unchanged"):
            with ImmutableCheckout(fixture.write_tree(tree), commit_sha="c" * 40) as checkout:
                parser = get_parser("academy_page")
                actions = {
                    parser.upsert(item, self.source, media_store()).action
                    for item in parser.discover(checkout, self.source)
                }
            self.assertEqual(actions, {expected})
        self.assertEqual(
            SyncedDocument.objects.filter(content_kind="academy_page").count(), len(ALL_PAGES)
        )


class AcademyProgramFocusTests(TestCase):
    def test_primary_waitlist_and_link_to_planned_program(self) -> None:
        _clear_academy()
        pages = fixture.pages_copy()
        home, _ = next(page for page in pages.values() if page[0]["layout"] == "home")
        path = "/academy/program-updates/ai-engineering-part-time/"
        home["tracks"].update(
            primary="ai-engineering",
            overview=["Build and evaluate an LLM application."],
            planned={
                "heading": "Planned programs",
                "link_label": "Join the waitlist",
                "items": [
                    {
                        "label": "AI Engineering (Part-Time)",
                        "href": path,
                        "description": "A program for employed developers.",
                    }
                ],
            },
        )
        pages["part-time"] = (
            {
                "layout": "program_updates",
                "path": path,
                "title": "AI Engineering (Part-Time) waitlist",
                "description": "Updates on a planned program.",
                "heading": "AI Engineering (Part-Time)",
                "lead": "Join the waitlist for updates.",
                "track": "ai-engineering",
                "interest": "ai-engineering-part-time",
                "noindex": True,
            },
            "",
        )
        agentic, _ = next(
            page
            for page in pages.values()
            if page[0]["layout"] == "program"
            and page[0]["program"]["slug"] == "agentic-engineering"
        )
        agentic_updates = "/academy/program-updates/agentic-engineering/"
        agentic.update(planned_updates=agentic_updates, noindex=True)
        pages["agentic-updates"] = (
            {
                **pages["part-time"][0],
                "path": agentic_updates,
                "track": "agentic-engineering",
                "interest": "agentic-engineering",
            },
            "",
        )
        fixture.publish(fixture.academy_tree(pages))
        home_response = self.client.get("/academy")
        self.assertContains(home_response, 'data-track="ai-engineering"')
        self.assertNotContains(home_response, 'name="program"')
        self.assertContains(home_response, f'href="{path.rstrip("/")}"')
        planned_response = self.client.get(path.rstrip("/"))
        self.assertContains(planned_response, 'data-track="ai-engineering"')
        self.assertContains(planned_response, 'data-planned-interest="ai-engineering-part-time"')
        self.assertNotContains(planned_response, 'name="payment_plan"')
        self.assertRedirects(
            self.client.get("/academy/agentic-engineering?utm_source=guide"),
            f"{agentic_updates.rstrip('/')}?utm_source=guide",
        )
        guide = self.client.get("/academy/bildungsgutschein")
        self.assertContains(guide, "/academy/ai-engineering/overview-de.pdf")
        self.assertNotContains(guide, "/academy/agentic-engineering/overview-de.pdf")
        self.assertNotContains(
            self.client.get("/academy/sitemap.xml"),
            "<loc>https://datatalks.club/academy/agentic-engineering</loc>",
        )


class AcademySyncTests(TestCase):
    """The supported entry point, ``sync_content_source``, over a local checkout."""

    def setUp(self) -> None:
        SyncedDocument.objects.filter(source__slug="dtc-content").delete()
        self.source = fixture.editorial_source()
        self.repository = fixture.git_repository(fixture.academy_tree())

    def test_sync_publishes_the_academy_and_a_second_sync_changes_nothing(self) -> None:
        log = sync_content_source(self.source, repo_dir=str(self.repository), force=True)
        self.assertEqual(log.status, SyncStatus.SUCCESS, log.errors)
        self.assertEqual(self.client.get("/academy").status_code, 200)
        before = dict(
            SyncedDocument.objects.filter(source=self.source).values_list("stable_key", "checksum")
        )
        log = sync_content_source(self.source, repo_dir=str(self.repository), force=True)
        self.assertEqual(log.status, SyncStatus.SUCCESS, log.errors)
        self.assertEqual((log.items_created, log.items_updated, log.items_deleted), (0, 0, 0))
        after = dict(
            SyncedDocument.objects.filter(source=self.source).values_list("stable_key", "checksum")
        )
        self.assertEqual(after, before)
        self.assertIn("images/academy/portrait.jpg", after)


class AcademyTemplateContractTests(SimpleTestCase):
    def test_articles_use_the_blog_templates_rather_than_their_own(self) -> None:
        from academy.views import SHARED_TEMPLATES

        self.assertEqual(
            SHARED_TEMPLATES,
            {"article": "public/article_detail.html", "articles": "public/collection_hub.html"},
        )
        for layout in SHARED_TEMPLATES:
            self.assertFalse(
                (REPOSITORY_ROOT / f"academy/templates/academy/{layout}.html").exists()
            )

    def test_every_page_extends_the_shared_content_page(self) -> None:
        for name in TEMPLATES:
            with self.subTest(template=name):
                source = (REPOSITORY_ROOT / f"academy/templates/academy/{name}.html").read_text()
                self.assertIn('{% extends "core/content_page.html" %}', source)
                self.assertNotIn("<!DOCTYPE html>", source)
                self.assertNotIn('class="band ', source)
                self.assertIn('{% include "academy/_styles.html" %}', source)

    def test_templates_stay_readable(self) -> None:
        from core.accessibility_registry import template_readability_issues

        failures: list[str] = []
        for path in sorted((REPOSITORY_ROOT / "academy/templates/academy").glob("*.html")):
            failures.extend(
                f"{path.name}:{issue}" for issue in template_readability_issues(path.read_text())
            )
        self.assertEqual(failures, [])


class AcademyNoDeployEditingTests(TestCase):
    """Inline Markdown links and optional extra sections on home and program pages."""

    def setUp(self) -> None:
        SyncedDocument.objects.filter(source__slug="dtc-content").delete()
        self.source = fixture.editorial_source()

    def test_voucher_application_question_renders_as_visible_home_prose(self) -> None:
        question = "How does a Bildungsgutschein application work, step by step?"
        answer = (
            "First, join the waitlist for the Academy. Then book an appointment with your adviser "
            "at the Agentur für Arbeit or the Jobcenter, and tell them about your plan early. "
            "Your adviser decides whether you get a Bildungsgutschein, and that decision is "
            "separate from getting a seat. A voucher can pay for this program only after its AZAV "
            "certification is complete. The funding decision is expected in January-February 2027, "
            "so today the funding is coming soon, not yet available."
        )
        files = fixture.academy_tree()
        files["academy/index.md"] = (
            files["academy/index.md"]
            .decode()
            .replace(
                "\nschema:",
                "\nextra_sections:\n"
                "  - id: bildungsgutschein-application\n"
                f"    heading: {question}\n"
                f"    body: {answer}\n"
                "schema:",
            )
            .encode()
        )
        repo = fixture.git_repository(files)
        log = sync_content_source(self.source, repo_dir=str(repo), force=True)
        self.assertEqual(log.status, SyncStatus.SUCCESS, log.errors)

        home = self.client.get("/academy")
        rendered_block = (
            '<section class="academy-section academy-band band-cream" '
            'id="bildungsgutschein-application" aria-labelledby="extra-section-1-heading">'
            '<div class="academy-chapter"><div class="band-head"><div>'
            f'<h2 id="extra-section-1-heading">{question}</h2>'
            f'</div></div><div class="prose"><p>{answer}</p></div></div></section>'
        )
        self.assertContains(home, rendered_block, count=1, html=True)
        block_and_after = home.content.decode().split('id="bildungsgutschein-application"', 1)[1]
        after_block = block_and_after.split("</section>", 1)[1]
        self.assertRegex(after_block, r"^\s*</div>\s*</section>\s*</main>")
        self.assertNotContains(self.client.get("/academy/ai-engineering"), question)

    def test_inline_links_and_extra_sections_render_on_home_and_program(self) -> None:
        files = fixture.academy_tree()
        files["academy/index.md"] = (
            re.sub(
                r"(?m)^  lead: .*$",
                '  lead: "Two full-time programs from [DataTalks.Club](https://datatalks.club)."',
                files["academy/index.md"].decode(),
            )
            .replace(
                "\nschema:",
                "\nextra_sections:\n"
                "  - id: community-resources\n"
                "    heading: Community resources\n"
                "    body: Read the [free guides](/academy/guides/) or join Slack.\n"
                "    links:\n"
                "      - label: Browse free courses\n"
                "        href: /courses\n"
                "schema:",
            )
            .encode()
        )
        files["academy/ai-engineering.md"] = (
            re.sub(
                r"(?m)^  lead: .*$",
                '  lead: "Build LLM apps with [AI Engineering Buildcamp](https://aishippinglabs.com/courses/ai-buildcamp)."',
                files["academy/ai-engineering.md"].decode(),
            )
            .replace(
                "\nfit_first:",
                "\nextra_sections:\n"
                "  - id: alumni-notes\n"
                "    heading: What graduates build\n"
                "    body: See [project examples](/courses/projects) from past cohorts.\n"
                "    links:\n"
                "      - label: All guides\n"
                "        href: /academy/guides/\n"
                "fit_first:",
            )
            .encode()
        )
        repo = fixture.git_repository(files)
        log = sync_content_source(self.source, repo_dir=str(repo), force=True)
        self.assertEqual(log.status, SyncStatus.SUCCESS, log.errors)

        home = self.client.get("/academy")
        self.assertEqual(home.status_code, 200)
        self.assertContains(home, '<a href="https://datatalks.club">DataTalks.Club</a>')
        self.assertContains(home, 'id="community-resources"')
        self.assertContains(home, "Community resources")
        self.assertContains(home, '<a href="/academy/guides">free guides</a>')
        self.assertContains(home, 'href="/courses"')

        program = self.client.get("/academy/ai-engineering")
        self.assertEqual(program.status_code, 200)
        self.assertContains(
            program,
            '<a href="https://aishippinglabs.com/courses/ai-buildcamp">'
            "AI Engineering Buildcamp</a>",
        )
        self.assertContains(program, 'id="alumni-notes"')
        self.assertContains(program, "What graduates build")
        self.assertContains(program, '<a href="/courses/projects">project examples</a>')
        # JSON-LD structured data strips Markdown syntax to plain text.
        self.assertContains(program, "Build LLM apps with AI Engineering Buildcamp.")
        self.assertNotContains(program, "[AI Engineering Buildcamp](")
