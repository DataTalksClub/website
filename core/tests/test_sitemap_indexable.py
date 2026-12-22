"""No URL the public sitemap lists may be noindex, in the header or the page's own meta.

The apex drops its blanket ``noindex`` only for clean public responses, so a view that is
classified private (or sets a cookie) silently kept 431 event pages and every course module
out of search while the sitemap listed them.  This walks the sitemap the way a crawler does.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from urllib.parse import urlsplit

from django.test import Client, override_settings

from academy.tests import content as academy_fixture
from courses.tests.test_shared_course_routes import SharedWorldTestCase
from events.identity import create_event_identity
from test_support.event_pictures import TEST_EVENT_PICTURE

LOC = re.compile(r"<loc>([^<]+)</loc>")
NOINDEX_META = re.compile(r"<meta[^>]+name=[\"']robots[\"'][^>]*noindex", re.IGNORECASE)
LEGAL_PATHS = {"/terms", "/privacy", "/impressum"}


@override_settings(
    ALLOWED_HOSTS=["datatalks.club", "testserver"],
    NOINDEX=True,
    APEX_CUTOVER_ENABLED=True,
)
class SitemapUrlsAreIndexableTests(SharedWorldTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.event = create_event_identity(
            picture=TEST_EVENT_PICTURE,
            title="A public session",
            event_type="webinar",
            speakers=[("janedoe", "Jane Doe")],
            description="What the session is about.",
            starts_at=datetime(2030, 1, 7, 16, tzinfo=UTC),
        )
        self.past_event = create_event_identity(
            picture=TEST_EVENT_PICTURE,
            title="A past session",
            event_type="webinar",
            speakers=[("janedoe", "Jane Doe")],
            description="What happened.",
            starts_at=datetime(2021, 1, 7, 16, tzinfo=UTC),
        )
        # The Academy sitemap is walked too: its listed pages must answer 200.
        academy_fixture.publish()

    def get(self, path: str):
        # A crawler carries no cookies: a fresh client per request, never a shared jar.
        return Client().get(path, HTTP_HOST="datatalks.club", secure=True)

    def sitemap_paths(self) -> list[str]:
        index = self.get("/sitemap.xml")
        self.assertEqual(index.status_code, 200)
        paths: list[str] = []
        for child in LOC.findall(index.content.decode()):
            response = self.get(urlsplit(child).path)
            if response.status_code == 404:
                continue  # a section with nothing published
            self.assertEqual(response.status_code, 200, child)
            for loc in LOC.findall(response.content.decode()):
                parts = urlsplit(loc)
                paths.append(parts.path + (f"?{parts.query}" if parts.query else ""))
        return paths

    def test_no_sitemap_url_is_noindex(self) -> None:
        paths = self.sitemap_paths()
        # The fixtures must actually reach the two page kinds that regressed.
        self.assertIn(f"/events/{self.event.public_id}/{self.event.slug}", paths)
        self.assertIn(f"/events/{self.past_event.public_id}/{self.past_event.slug}", paths)
        self.assertIn(self.module_url(), paths)
        self.assertIn("/academy/guides/synthetic", paths)
        for path in paths:
            with self.subTest(path=path):
                response = self.get(path)
                self.assertEqual(response.status_code, 200)
                self.assertNotIn("noindex", response.get("X-Robots-Tag", "").lower())
                if response.get("Content-Type", "").startswith("text/html"):
                    self.assertIsNone(NOINDEX_META.search(response.content.decode()))

    def test_academy_trailing_slash_spellings_redirect_to_each_sitemap_page(self) -> None:
        pages = [
            path
            for path in self.sitemap_paths()
            if path == "/academy" or (path.startswith("/academy/") and not path.endswith(".pdf"))
        ]
        self.assertIn("/academy/guides/synthetic", pages)
        for path in pages:
            with self.subTest(path=path):
                self.assertFalse(path.endswith("/"))
                response = self.get(f"{path}/")
                self.assertEqual(response.status_code, 301)
                self.assertEqual(response["Location"], path)
                self.assertEqual(self.get(path).status_code, 200)
        for path in ("/academy/guides/unknown", "/academy/guides/unknown/"):
            self.assertEqual(self.get(path).status_code, 404)
        query = self.get("/academy/guides/synthetic/?utm_source=x&x=%2F&x=")
        self.assertEqual(query["Location"], "/academy/guides/synthetic?utm_source=x&x=%2F&x=")

    def test_repeat_event_fetch_stays_indexable(self) -> None:
        # The second anonymous fetch can be answered without a fresh CSRF cookie.
        path = f"/events/{self.event.public_id}/{self.event.slug}"
        for _ in range(3):
            response = self.get(path)
            self.assertNotIn("noindex", response.get("X-Robots-Tag", "").lower())

    def test_legal_pages_stay_noindex_and_out_of_the_sitemap(self) -> None:
        paths = self.sitemap_paths()
        for path in LEGAL_PATHS:
            with self.subTest(path=path):
                self.assertNotIn(path, paths)
                body = self.get(path).content.decode()
                self.assertRegex(body, NOINDEX_META)

    def test_query_variants_stay_noindex(self) -> None:
        response = self.get(f"{self.module_url()}?cohort=2026")
        self.assertIn("noindex", response["X-Robots-Tag"])
        response = self.get(f"/events/{self.event.public_id}/{self.event.slug}?registered=closed")
        self.assertIn("noindex", response["X-Robots-Tag"])
