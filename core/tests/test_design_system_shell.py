"""One shell for every public design-system page.

The public pages either extend a shared document parent or include the shell
partials directly when they are intentionally bespoke.  For a while each page
also inlined its own copy of the masthead, the footer and the script block.
Copying a shell five times is how `/slack` left the primary navigation and
`user_menu.js` left the script set without a single test going red: every page
still passed its own contracts, and nothing compared the pages to each other.

These tests do that comparison.  The shell now lives in
``core/_site_shell_head.html`` and ``core/_site_shell_foot.html``; a page that
forks it, drops an entry from it, or forgets to include it fails here.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Protocol, cast
from urllib.parse import urlsplit

from django.contrib.auth import get_user_model
from django.template.loader import get_template
from django.templatetags.static import static
from django.test import TestCase
from django.urls import reverse

from accounts.navigation import login_url_for_path
from content import catalogue, wiki_reader
from courses.models.cohort import Cohort
from courses.models.learner_profile import LearnerProfile
from events.queries import published_event_records

# Every public page in the design system, and the navigation entry each one is.
# A new page in the system belongs in this list.
DESIGN_SYSTEM_TEMPLATES = (
    "core/home.html",
    "core/parquet_viewer.html",
    "courses/course_list.html",
    "courses/course.html",
    "public/events.html",
    "public/event_detail.html",
    "public/podcast_hub.html",
    "public/podcast_detail.html",
    "public/wiki_hub.html",
    "public/wiki_search.html",
    "public/wiki_graph.html",
    "public/wiki_special.html",
    "public/wiki_detail.html",
    # One template behind two navigation entries: the blog hub and the books hub.
    "public/collection_hub.html",
    "public/person_detail.html",
    "public/article_detail.html",
    # One document behind every page that is a heading and some prose: the three
    # legal pages (/terms, /privacy, /impressum), /slack, and the page a lost
    # visitor lands on.  They are the same shape, so the shell they carry lives
    # in the text page they share.  (The error page is in the system too — a lost
    # visitor still needs the navigation — but it is not in `page_paths` below,
    # which asserts a 200.)
    "public/text_page.html",
    # The documentation index and one documentation page; the section tree they
    # share is the source-backed navigation from issue #176.
    "review/docs_home.html",
    "review/docs_detail.html",
    # The FAQ hub, one course FAQ and one of its modules; the hub indexes the
    # courses, the course FAQ searches them and lists its modules, and a module
    # page is the question-and-answer list behind it.
    "review/faq_home.html",
    "review/course_faq.html",
    "review/course_faq_module.html",
    # The enrolled learner's own pages, below the course page: the course
    # dashboard, the per-course enrollment profile, the registration campaign
    # landing page, the year in review and one person's shareable copy of it,
    # and the courses landing greeting.  They are learner surfaces rather than
    # public indexes, so they are not in `page_paths` below (each needs its own
    # signed-in or seeded fixture), but they carry the same shell.
    "courses/dashboard.html",
    "courses/enrollment.html",
    "courses/register.html",
    "courses/wrapped.html",
    "courses/user_wrapped.html",
    # The scoring and submission surfaces below a course: the leaderboard, one
    # student's score breakdown, the form that flags a leaderboard record, one
    # homework, its public statistics and its submissions list.  Learner
    # surfaces again, so they are not in `page_paths` below.
    "courses/leaderboard.html",
    "courses/leaderboard_score_breakdown.html",
    "courses/leaderboard_complaint.html",
    "homework/homework.html",
    "homework/stats.html",
    # The account entrance family: the pages a visitor meets between deciding to
    # join and being signed in.  Sign in, sign out and the provider outcomes were
    # rebuilt with the rest of the system; sign up, its closed state, the four
    # password-reset steps and the inactive-account notice joined afterwards.
    # They are signed-out surfaces with their own fixtures, so they are not in
    # `page_paths` below, but the shell they carry has to be the same one.
    "accounts/login.html",
    "account/logout.html",
    "account/signup.html",
    "account/signup_closed.html",
    "account/account_inactive.html",
    "account/password_reset.html",
    "account/password_reset_done.html",
    "account/password_reset_from_key.html",
    "account/password_reset_from_key_done.html",
    "socialaccount/signup.html",
    # The Academy pages (/academy/...), synced content in the ordinary content
    # page shell; their own tests publish the content they render.
    "academy/home.html",
    "academy/program.html",
    "academy/sessions.html",
    "academy/materials.html",
    "academy/confirm.html",
    "academy/guide.html",
    "academy/faq.html",
    "academy/legal.html",
)
SHELL_PARTIALS = ("core/_site_shell_head.html", "core/_site_shell_foot.html")

# The primary navigation in document order: grouped as Learn, Community and Read
# (site feedback 2.1), each group keeping the stored order of its entries.  Slack
# is the community's main gathering place and stays in the row on every page. FAQ
# moved off the global masthead onto the course pages that actually need it, and
# Sponsors moved to the footer, so neither is one of these entries.
# Resources (the downloadable catalogue) joined Learn in intake a4b29400.
# A signed-out visitor gets one more entry after these eleven: the one-line phone
# masthead (issue #179) folds "Log in" into the panel below 40rem, so the shell
# renders it there for every anonymous request.
EXPECTED_NAVIGATION_GROUPS = ("Learn", "Community", "Read")
EXPECTED_NAVIGATION = (
    ("Courses", "course_list"),
    ("Academy", "academy:home"),
    ("Resources", "resources"),
    ("Events", "events"),
    ("Podcast", "podcast"),
    ("Slack", "slack"),
    ("Blog", "articles"),
    ("Wiki", "wiki-home"),
    ("Books", "books"),
    ("Docs", "docs-home"),
    ("Newsletter", "newsletter"),
)

# The scripts every page in the system runs, in the order the shell loads them.
EXPECTED_SCRIPTS = (
    "timezone_preference.js",
    "core/code_blocks.js",
    "user_menu.js",
    "core/media_fallback.js",
    "core/site_navigation.js",
    "core/accessibility.js",
    "core/analytics_preferences.js",
)


class TemplateOrigin(Protocol):
    name: str


class ResolvedTemplate(Protocol):
    origin: TemplateOrigin | None


NAVIGATION_BLOCK = re.compile(
    r'<div id="site-navigation-links"[^>]*>(.*?)</div>\s*</div>\s*<div class="masthead-actions">',
    re.S,
)
NAVIGATION_GROUP_TOGGLE = re.compile(
    r'<button\s+class="nav-link nav-group-toggle[^"]*"[^>]*>([^<]*)<', re.S
)
NAVIGATION_LINK = re.compile(r"<a\b(?P<attributes>[^>]*)>(?P<label>.*?)</a>", re.S)
SCRIPT_SOURCE = re.compile(r'<script src="([^"]+)"')


def navigation_entries(body: str) -> list[tuple[str, str, bool]]:
    """Return (label, href, is-current) for each primary navigation link."""

    block = NAVIGATION_BLOCK.search(body)
    assert block is not None, "the page has no #site-navigation-links row"
    entries = []
    for link in NAVIGATION_LINK.finditer(block.group(1)):
        attributes = link.group("attributes")
        href = re.search(r'href="([^"]+)"', attributes)
        assert href is not None, attributes
        entries.append(
            (
                " ".join(link.group("label").split()),
                href.group(1),
                'aria-current="page"' in attributes,
            )
        )
    return entries


class PublicPageFixtures(TestCase):
    """The fixture records and the main public URLs, shared with
    core/tests/test_document_titles.py.  No tests of its own."""

    course: Cohort
    episode: dict[str, Any]
    wiki_page: dict[str, Any]
    person: dict[str, Any]
    article: dict[str, Any]
    event: dict[str, Any] | None

    @classmethod
    def setUpTestData(cls) -> None:
        cls.course = Cohort.objects.create(
            title="Shell parity course",
            slug="shell-parity-course",
            description="Fixture for the design system shell comparison.",
            visible=True,
        )
        cls.episode = catalogue.podcasts()[0]
        cls.wiki_page = wiki_reader.wiki_pages()[0]
        # The reference fixture's richest synthetic profile: it carries the
        # credits across collections that a person page draws on, so the shell
        # comparison sees the page in its fullest ordinary shape.
        cls.person = catalogue.people_by_slug()["synthetic-rich-profile"]
        cls.article = catalogue.articles()[0]
        # Events are database rows: the shell comparison covers the event page
        # only when the content import has published one.
        published = published_event_records()
        cls.event = published[0] if published else None

    def page_paths(self) -> dict[str, str]:
        event_page = {"event page": self.event["public_path"]} if self.event else {}
        return {
            **event_page,
            "home": reverse("home"),
            "courses index": reverse("course_list"),
            "course page": reverse(
                "cohort",
                kwargs={
                    "course_slug": self.course.course.slug,
                    "cohort_identifier": self.course.identifier,
                },
            ),
            "events index": reverse("events"),
            "past events": reverse("events-past"),
            "podcast index": reverse("podcast"),
            "podcast episode": self.episode["public_path"],
            "wiki hub": reverse("wiki-home"),
            "wiki search": f"{reverse('wiki-search')}?q=machine+learning",
            "wiki graph": reverse("wiki-graph"),
            "wiki special pages": reverse("wiki-special"),
            "wiki page": self.wiki_page["public_path"],
            # Both collections the shared collection hub serves, because a page
            # that branches on its collection can lose the shell in one branch.
            "blog index": reverse("articles"),
            "books index": reverse("books"),
            "person profile": self.person["public_path"],
            "blog article": self.article["public_path"],
            # The documentation index and one page below it, because the docs
            # pages are two templates sharing one section tree.
            "docs index": reverse("docs-home"),
            "docs page": "/docs/courses/ai-dev-tools-zoomcamp/getting-started/",
            # The FAQ hub, the smallest course FAQ and one of its modules,
            # because the three are separate templates rather than one page in
            # several states.
            "faq index": reverse("faq-home"),
            "faq course": reverse("course_faq", kwargs={"course_slug": "ai-dev-tools-zoomcamp"}),
            "faq module": reverse(
                "course_faq_module",
                kwargs={
                    "course_slug": "ai-dev-tools-zoomcamp",
                    "section_id": "synthetic-section-5",
                },
            ),
            # All three legal documents, because they share one base and a page
            # that overrides a block can still lose the shell in one branch.
            "terms": reverse("terms"),
            "privacy": reverse("privacy"),
            "impressum": reverse("impressum"),
            # The page that lost the Slack link when the shell was copied.
            "slack": reverse("slack"),
        }


class DesignFiveAShellTests(PublicPageFixtures):
    """Render every page in the system and compare their shells to each other."""

    def rendered_pages(self) -> dict[str, str]:
        bodies = {}
        for name, path in self.page_paths().items():
            response = self.client.get(path)
            self.assertEqual(response.status_code, 200, name)
            for partial in SHELL_PARTIALS:
                self.assertTemplateUsed(response, partial, msg_prefix=name)
            bodies[name] = response.content.decode()
        return bodies

    def test_every_design_system_page_offers_the_same_navigation_entries(self) -> None:
        destinations = [(label, reverse(route)) for label, route in EXPECTED_NAVIGATION]
        paths = self.page_paths()

        for name, body in self.rendered_pages().items():
            with self.subTest(page=name):
                entries = navigation_entries(body)
                # Signed out, the panel closes with "Log in" (its phone-width home
                # since the one-line masthead), pointing back at the page it is on.
                # The shell derives next from request.path, so a query string (the
                # wiki search page) is not part of the return destination.
                login = login_url_for_path(urlsplit(paths[name]).path)
                expected = [*destinations, ("Log in", login)]
                self.assertEqual([(label, href) for label, href, _ in entries], expected)

    def test_every_design_system_page_groups_the_navigation(self) -> None:
        for name, body in self.rendered_pages().items():
            with self.subTest(page=name):
                block = NAVIGATION_BLOCK.search(body)
                assert block is not None
                groups = [
                    label.strip() for label in NAVIGATION_GROUP_TOGGLE.findall(block.group(1))
                ]
                self.assertEqual(groups, list(EXPECTED_NAVIGATION_GROUPS))
                self.assertNotIn(f'href="{reverse("sponsors")}"', block.group(1))

    def test_every_design_system_page_footer_keeps_only_what_the_masthead_lacks(self) -> None:
        for name, body in self.rendered_pages().items():
            with self.subTest(page=name):
                footer = body.split('<footer class="site-footer">', 1)[1]
                # The masthead carries every section; the footer keeps only the
                # plain Academy link, the sponsorship article (Sponsors is not
                # in the masthead), the social icons and the legal line.
                for label, route in EXPECTED_NAVIGATION:
                    if label == "Academy":
                        continue
                    self.assertNotIn(f'href="{reverse(route)}">{label}</a>', footer)
                self.assertIn('href="/academy/">Academy</a>', footer)
                self.assertIn('href="/blog/sponsor-datatalks-club.html">Sponsor us</a>', footer)
                for href in (
                    "https://www.youtube.com/@DataTalksClub",
                    "https://www.linkedin.com/company/datatalks-club/",
                    "https://x.com/DataTalksClub",
                    "https://github.com/DataTalksClub",
                    "https://www.instagram.com/datatalksclub/",
                    "https://www.tiktok.com/@datatalksclub",
                    "https://bsky.app/profile/datatalksclub.bsky.social",
                    "https://mastodon.social/@datatalksclub",
                    "/terms",
                    "/privacy",
                    "/impressum",
                ):
                    self.assertIn(f'href="{href}"', footer)

    def test_signed_in_panels_offer_the_ten_destinations_and_no_login(self) -> None:
        """The account menu owns auth once signed in; the panel goes back to eleven."""

        user = get_user_model().objects.create_user(
            username="shell-reader@example.invalid",
            email="shell-reader@example.invalid",
        )
        self.client.force_login(user)
        expected = [(label, reverse(route)) for label, route in EXPECTED_NAVIGATION]

        for name, body in self.rendered_pages().items():
            with self.subTest(page=name):
                entries = navigation_entries(body)
                self.assertEqual([(label, href) for label, href, _ in entries], expected)

    def test_the_masthead_theme_pill_is_the_signed_out_control_only(self) -> None:
        """A signed-in member keeps their theme in account settings, not the masthead.

        The pill writes ``localStorage['darkMode']``, which is the only place a
        visitor without an account can keep a theme, so it stays for them.  A
        signed-in member's theme is ``LearnerProfile.dark_mode``, rendered into the
        body server-side and changed in Account settings, so the pill would be a
        second control over the same preference and a second place to store it.
        """

        for name, body in self.rendered_pages().items():
            with self.subTest(page=name, session="signed out"):
                self.assertIn('id="dark-mode-toggle"', body)

        user = get_user_model().objects.create_user(
            username="theme-reader@example.invalid",
            email="theme-reader@example.invalid",
        )
        self.client.force_login(user)

        for name, body in self.rendered_pages().items():
            with self.subTest(page=name, session="signed in"):
                self.assertNotIn('id="dark-mode-toggle"', body)
                self.assertNotIn('id="dark-mode-label"', body)
                # The account menu is still the route to the preference.
                self.assertIn(f'href="{reverse("account_settings")}"', body)

    def test_a_signed_in_theme_is_rendered_before_any_script_runs(self) -> None:
        """No flash: the theme is in the markup, not applied after paint.

        The pre-paint bootstrap only ever reads the browser key for a signed-out
        visitor, so a stale ``darkMode`` value left by an earlier signed-out
        session cannot fight the account after login.
        """

        user = get_user_model().objects.create_user(
            username="dark-reader@example.invalid",
            email="dark-reader@example.invalid",
        )
        # The preference lives on the learner profile row since D3.1a; the
        # shell reads it from there.
        LearnerProfile.objects.create(user=user, dark_mode=True)
        self.client.force_login(user)

        for name, body in self.rendered_pages().items():
            with self.subTest(page=name):
                self.assertIn('data-dark-mode="true"', body)
                self.assertIn("dark dark-mode", body)
                self.assertIn("body.getAttribute('data-authenticated') !== 'true'", body)

    def test_every_design_system_page_reaches_the_community_slack(self) -> None:
        """The regression that started this: four pages had no Slack link at all."""

        for name, body in self.rendered_pages().items():
            with self.subTest(page=name):
                slack = [href for label, href, _ in navigation_entries(body) if label == "Slack"]
                self.assertEqual(slack, [reverse("slack")])

    def test_every_design_system_page_reaches_the_academy(self) -> None:
        """The Academy sits in the primary row on every page; the closing stripe
        shows only on the catalogue and the course landing pages, never inside a
        course (modules, lessons); home has its own comparison section."""

        stripe_pages = {"courses index", "course page"}
        for name, body in self.rendered_pages().items():
            with self.subTest(page=name):
                academy = [
                    href for label, href, _ in navigation_entries(body) if label == "Academy"
                ]
                self.assertEqual(academy, ["/academy/"])
                if name in stripe_pages:
                    self.assertIn("data-academy-cta", body)
                    self.assertIn("Full-time courses at DataTalks.Club Academy", body)
                    self.assertIn("Check out DataTalks.Club Academy.", body)
                else:
                    self.assertNotIn("data-academy-cta", body)

    def test_tour_and_academy_stripes_never_stack_and_tour_is_selective(self) -> None:
        """Academy stripe appears on Courses; Tour stripe appears only on
        newcomer-facing discovery pages, never stacked with Academy.  The Slack
        page closes on its own panel, so it carries no stripe."""

        tour_stripe_pages = {
            "events index",
            "past events",
            "event page",
            "podcast index",
            "podcast episode",
            "wiki hub",
            "wiki search",
            "wiki graph",
            "wiki special pages",
            "wiki page",
            "blog index",
            "books index",
            "blog article",
            "docs index",
            "docs page",
            "faq index",
            "faq course",
            "faq module",
        }
        for name, body in self.rendered_pages().items():
            with self.subTest(page=name):
                has_academy = "data-academy-cta" in body
                has_tour = "tour-cta-heading" in body
                self.assertFalse(has_academy and has_tour)
                if name in tour_stripe_pages:
                    self.assertTrue(has_tour)
                else:
                    self.assertFalse(has_tour)

    def test_every_design_system_page_marks_only_the_entry_it_is(self) -> None:
        expected_current = {
            "home": None,
            "courses index": "Courses",
            "course page": "Courses",
            "events index": "Events",
            "past events": "Events",
            "event page": "Events",
            "podcast index": "Podcast",
            "podcast episode": "Podcast",
            "wiki hub": "Wiki",
            "wiki search": "Wiki",
            "wiki graph": "Wiki",
            "wiki special pages": "Wiki",
            "wiki page": "Wiki",
            "blog index": "Blog",
            "books index": "Books",
            # A profile sits under no navigation entry: the site offers no people
            # index, so the row marks nothing while the page is open.
            "person profile": None,
            "blog article": "Blog",
            "docs index": "Docs",
            "docs page": "Docs",
            # FAQ was dropped from the global primary nav (52814b33): the pages
            # publish, but no primary entry marks while they are open.
            "faq index": None,
            "faq course": None,
            "faq module": None,
            # The legal documents sit under no navigation entry; the footer's own
            # Legal navigation is how a reader reaches them.
            "terms": None,
            "privacy": None,
            "impressum": None,
            "slack": "Slack",
        }

        for name, body in self.rendered_pages().items():
            with self.subTest(page=name):
                entries = navigation_entries(body)
                current = [label for label, _href, is_current in entries if is_current]
                self.assertEqual(
                    current,
                    [] if expected_current[name] is None else [expected_current[name]],
                )

    def test_every_design_system_page_loads_the_same_script_set(self) -> None:
        """user_menu.js closes the account menu, and left every page with the rebuild."""

        expected = [static(source) for source in EXPECTED_SCRIPTS]

        for name, body in self.rendered_pages().items():
            with self.subTest(page=name):
                sources = SCRIPT_SOURCE.findall(body)
                # A page may append its own scripts, never reorder or drop the shared set.
                self.assertEqual(sources[: len(expected)], expected)

    def test_no_design_system_page_keeps_its_own_copy_of_the_shell(self) -> None:
        """The shell is included, never inlined: that is what stops the next drift."""

        for name in DESIGN_SYSTEM_TEMPLATES:
            with self.subTest(template=name):
                source_parts = []
                template_name = name
                while template_name:
                    origin = cast(ResolvedTemplate, get_template(template_name)).origin
                    if origin is None:
                        self.fail(f"template has no loader origin: {template_name}")
                    source = Path(origin.name).read_text(encoding="utf-8")
                    source_parts.append(source)
                    source_without_comments = re.sub(
                        r"\{%\s*comment\s*%\}.*?\{%\s*endcomment\s*%\}",
                        "",
                        source,
                        flags=re.DOTALL,
                    )
                    extends = re.search(
                        r"\{%\s*extends\s+[\"']([^\"']+)[\"']\s*%\}",
                        source_without_comments,
                    )
                    template_name = extends.group(1) if extends else ""

                inherited_source = "\n".join(source_parts)
                for partial in SHELL_PARTIALS:
                    self.assertIn(f'{{% include "{partial}" %}}', inherited_source)
                self.assertNotIn('<header class="masthead">', source)
                self.assertNotIn("analytics_preferences.js", source)
