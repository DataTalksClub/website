"""The page-not-found page on the design system (issue #179).

`templates/404.html` is the one page in the system that renders while something
has already gone wrong: `content.public_views._public_not_found` renders it with
no page context at all, and Django's own handler404 can render it under a URLconf
that does not hold every route the site normally has.  It therefore gets the
shared shell — a lost visitor still needs the navigation — but nothing that
depends on context a failed request may not have supplied.
"""

from __future__ import annotations

import re

from django.template.loader import render_to_string
from django.test import TestCase, override_settings
from django.urls import path, reverse

from core.views import liveness
from test_support.css_rules import foreign_stylesheets, links_the_design_system

RETIRED_ASSETS = (
    "/static/courses.css",
    "/static/core/site_shell.css",
    "/static/core/accessibility.css",
    "tailwindcss",
    "fontawesome",
)
TEMPLATE_SYNTAX = ("{#", "#}", "{%", "%}", "{{", "}}")

# A deliberately reduced URLconf: no home, no wiki, no dark-mode toggle.  Django's
# default handler404 renders `404.html` against whatever URLconf is in force, and
# an error page that cannot reverse a route must shorten rather than raise — a
# NoReverseMatch there turns a 404 into a 500.
urlpatterns = [path("health/live", liveness, name="health-live")]

# The heading is a slot in the shared text page (issue #179), so it is indented
# inside its element rather than written on one line.
HEADING = re.compile(r'<h1\s+id="text-page-heading"\s*>\s*Page not found\s*</h1>')


class MissingPageTests(TestCase):
    def setUp(self) -> None:
        # The anonymous 404 body is rendered once per process and reused
        # (core.views._cached_anonymous_404_body); start from a render so the
        # template assertions see the templates this request rendered.
        from core import views

        views._anonymous_404_memo = None
        self.response = self.client.get("/not-a-public-route")
        self.assertEqual(self.response.status_code, 404)
        self.body = self.response.content.decode()

    def test_the_page_carries_one_inline_stylesheet_and_no_legacy_css(self) -> None:
        self.assertEqual(self.body.count("<style>"), 1)
        # The shared design-system sheet, not a fork of it.
        self.assertTrue(links_the_design_system(self.body))
        self.assertEqual(foreign_stylesheets(self.body), [])
        self.assertTrue(links_the_design_system(self.body))
        for retired in RETIRED_ASSETS:
            self.assertNotIn(retired, self.body, retired)

    def test_the_page_includes_the_shared_shell_instead_of_copying_it(self) -> None:
        for partial in ("core/_site_shell_head.html", "core/_site_shell_foot.html"):
            self.assertTemplateUsed(self.response, partial)

    def test_the_page_leaks_no_unrendered_template_syntax(self) -> None:
        for token in TEMPLATE_SYNTAX:
            self.assertNotIn(token, self.body, token)

    def test_the_page_is_the_shared_text_page_rather_than_a_document_of_its_own(
        self,
    ) -> None:
        """A heading, a sentence and two ways back is a text page (issue #179)."""

        self.assertTemplateUsed(self.response, "public/text_page.html")

    def test_the_page_states_the_miss_and_offers_both_ways_back(self) -> None:
        self.assertRegex(self.body, HEADING)
        self.assertEqual(self.body.count("<h1"), 1)
        self.assertIn("We couldn't find that page.", self.body)
        self.assertIn(f'href="{reverse("home")}"', self.body)
        self.assertIn(">Return home</a>", self.body)
        self.assertIn(f'href="{reverse("wiki-home")}"', self.body)
        self.assertIn(">Browse the Wiki</a>", self.body)

    def test_a_miss_is_not_a_destination_and_claims_no_canonical(self) -> None:
        self.assertNotIn('rel="canonical"', self.body)
        self.assertIn("<title>Page not found — DataTalks.Club</title>", self.body)

    def test_the_page_still_carries_the_navigation_a_lost_visitor_needs(self) -> None:
        self.assertIn('id="site-navigation-links"', self.body)
        self.assertIn(f'href="{reverse("slack")}"', self.body)

    def test_the_page_renders_without_any_page_context(self) -> None:
        """`_public_not_found` supplies no seo title, description or canonical."""

        body = render_to_string("404.html")

        self.assertRegex(body, HEADING)
        self.assertIn("<title>Page not found — DataTalks.Club</title>", body)

    @override_settings(ROOT_URLCONF=__name__)
    def test_the_page_renders_under_a_reduced_urlconf(self) -> None:
        response = self.client.get("/nothing-here")

        self.assertEqual(response.status_code, 404)
        body = response.content.decode()
        self.assertIn("Page not found", body)
        # The routes that cannot be reversed drop out of the page instead of raising.
        self.assertNotIn("Return home", body)
        self.assertNotIn("Browse the Wiki", body)

    def test_clean_unmatched_404_is_edge_cacheable_and_runs_no_warm_queries(self) -> None:
        self.assertEqual(self.response["Cache-Control"], "public, max-age=300")
        # Second miss with warm primary navigation runs zero DB queries.
        with self.assertNumQueries(0):
            second = self.client.get("/another-missing-page")
        self.assertEqual(second.status_code, 404)
        self.assertEqual(second["Cache-Control"], "public, max-age=300")

    def test_probe_and_asset_misses_return_plain_text_cacheable_404(self) -> None:
        for probe_path in (
            "/.well-known/assetlinks.json",
            "/.git/HEAD",
            "/wp-login.php",
            "/site.webmanifest",
        ):
            with self.subTest(path=probe_path):
                response = self.client.get(probe_path)
                self.assertEqual(response.status_code, 404)
                self.assertEqual(response["Content-Type"], "text/plain; charset=utf-8")
                self.assertEqual(response["Cache-Control"], "public, max-age=300")
                self.assertEqual(response.content, b"Not found.\n")

    def test_missing_static_asset_404_is_never_kept_by_a_shared_cache(self) -> None:
        # A rolling deploy can ask an old replica for the new release's hashed
        # file; the edge must not keep that miss (intake 29d35506).
        for asset_path in (
            "/static/core/missing-asset.webp",
            "/static/core/css/design-system.0123456789ab.css",
        ):
            with self.subTest(path=asset_path):
                response = self.client.get(asset_path)
                self.assertEqual(response.status_code, 404)
                self.assertEqual(response["Content-Type"], "text/plain; charset=utf-8")
                self.assertIn("no-store", response["Cache-Control"])
                self.assertNotIn("public", response["Cache-Control"])
                self.assertEqual(response.content, b"Not found.\n")

    def test_api_misses_return_fast_json_404_with_private_no_store(self) -> None:
        for api_path in (
            "/api/v1/users/self",
            "/api/v1/courses/de-zoomcamp/tabs",
        ):
            with self.subTest(path=api_path):
                response = self.client.get(api_path)
                self.assertEqual(response.status_code, 404)
                self.assertEqual(response["Content-Type"], "application/json")
                self.assertEqual(response.json(), {"error": "Not found."})
                self.assertIn("no-store", response["Cache-Control"])

    def test_fast_404_is_byte_identical_to_full_context_404(self) -> None:
        from django.contrib.auth.models import AnonymousUser
        from django.shortcuts import render
        from django.test import RequestFactory

        from core.views import page_not_found

        req = RequestFactory().get("/definitely-missing-404-parity")
        req.user = AnonymousUser()
        req.session = {}  # type: ignore[assignment]
        full_response = render(req, "404.html", status=404)
        fast_response = page_not_found(req)
        self.assertEqual(fast_response.content, full_response.content)

    def test_legacy_unmatched_paths_301_to_canonical_destinations(self) -> None:
        expected = {
            "/academy": "/academy/",
            "/academy/faq": "/academy/faq/",
            "/blog.html": "/blog",
            "/llm-zoomcamp.html": "/courses/llm-zoomcamp",
            "/de-zoomcamp.html": "/courses/de-zoomcamp",
            "/ml-zoomcamp.html": "/courses/ml-zoomcamp",
            "/rss": "/feed.xml",
            "/feed": "/feed.xml",
            "/sitemap_index.xml": "/sitemap.xml",
            "/joinslack": "/slack",
            "/community/slack": "/community/slack/",
            "/surveys/2025-2026/ai-engineering": "/courses",
            "/register/de-zoomcamp": "/courses/register/de-zoomcamp/",
        }
        for source, target in expected.items():
            with self.subTest(source=source):
                response = self.client.get(source, follow=False)
                self.assertEqual(response.status_code, 301)
                self.assertEqual(response["Location"], target)
                self.assertEqual(response["Cache-Control"], "public, max-age=300")
