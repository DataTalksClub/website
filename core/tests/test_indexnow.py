"""Tests for IndexNow key verification endpoint and post-deploy sitemap ping."""

from __future__ import annotations

import json
from io import StringIO
from unittest.mock import patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import Client, SimpleTestCase, TestCase, override_settings

from core.indexnow import (
    MAX_URLS_PER_BATCH,
    collect_sitemap_urls,
    diff_urls,
    is_valid_key,
    key_location,
    key_matches,
    parse_sitemap_xml,
    ping_indexnow,
    wait_for_key_file,
)
from core.models import IndexNowPingState

TEST_KEY = "a1b2c3d4e5f60718293a4b5c6d7e8f90"

SITEMAP_INDEX_XML = b"""<?xml version="1.0" encoding="UTF-8"?>
<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
  <sitemap><loc>https://datatalks.club/sitemaps/academy.xml</loc></sitemap>
  <sitemap><loc>https://datatalks.club/sitemaps/blog.xml</loc></sitemap>
  <sitemap><loc>https://example.com/sitemaps/foreign.xml</loc></sitemap>
</sitemapindex>
"""

ACADEMY_SITEMAP_XML = b"""<?xml version="1.0" encoding="UTF-8"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
  <url><loc>https://datatalks.club/academy/</loc></url>
  <url><loc>https://datatalks.club/academy/ai-engineering/</loc></url>
  <url><loc>https://datatalks.club/academy/ai-engineering/overview.pdf</loc></url>
  <url><loc>https://datatalks.club/academy/ai-engineering/overview-de.pdf</loc></url>
  <url><loc>https://datatalks.club/academy/agentic-engineering/overview.pdf</loc></url>
  <url><loc>https://datatalks.club/academy/agentic-engineering/overview-de.pdf</loc></url>
</urlset>
"""

BLOG_SITEMAP_V1_XML = b"""<?xml version="1.0" encoding="UTF-8"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
  <url><loc>https://datatalks.club/blog/first.html</loc><lastmod>2026-12-01</lastmod></url>
  <url><loc>https://datatalks.club/blog/second.html</loc><lastmod>2026-12-02</lastmod></url>
</urlset>
"""

BLOG_SITEMAP_V2_XML = b"""<?xml version="1.0" encoding="UTF-8"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
  <url><loc>https://datatalks.club/blog/first.html</loc><lastmod>2026-12-01</lastmod></url>
  <url><loc>https://datatalks.club/blog/second.html</loc><lastmod>2026-12-07</lastmod></url>
  <url><loc>https://datatalks.club/blog/third.html</loc><lastmod>2026-12-07</lastmod></url>
</urlset>
"""


class IndexNowKeyValidationTests(SimpleTestCase):
    def test_valid_and_invalid_keys(self) -> None:
        self.assertTrue(is_valid_key(TEST_KEY))
        self.assertTrue(is_valid_key("AbCd1234-ef56"))
        self.assertFalse(is_valid_key(""))
        self.assertFalse(is_valid_key("short"))
        self.assertFalse(is_valid_key("a" * 129))
        self.assertFalse(is_valid_key("bad_underscore_key"))
        self.assertFalse(is_valid_key("bad/slash/key"))

    def test_key_matches_and_location(self) -> None:
        self.assertTrue(key_matches(TEST_KEY, TEST_KEY))
        self.assertFalse(key_matches("0000000000000000", TEST_KEY))
        self.assertFalse(key_matches(TEST_KEY, ""))
        self.assertEqual(
            key_location("https://datatalks.club/", TEST_KEY),
            f"https://datatalks.club/{TEST_KEY}.txt",
        )


class IndexNowKeyViewTests(TestCase):
    @override_settings(INDEXNOW_KEY=TEST_KEY)
    def test_serves_matching_key_file_on_get_and_head(self) -> None:
        client = Client()
        response = client.get(f"/{TEST_KEY}.txt")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content.decode("utf-8"), TEST_KEY)
        self.assertEqual(response["Content-Type"], "text/plain; charset=utf-8")
        self.assertEqual(response["X-Content-Type-Options"], "nosniff")

        head = client.head(f"/{TEST_KEY}.txt")
        self.assertEqual(head.status_code, 200)
        self.assertEqual(head.content, b"")

    @override_settings(INDEXNOW_KEY=TEST_KEY)
    def test_rejects_mismatched_key_with_404_and_post_with_405(self) -> None:
        client = Client()
        self.assertEqual(client.get("/deadbeef12345678.txt").status_code, 404)
        post = client.post(f"/{TEST_KEY}.txt")
        self.assertEqual(post.status_code, 405)
        self.assertIn("no-store", post["Cache-Control"])

    @override_settings(INDEXNOW_KEY="")
    def test_returns_404_when_unconfigured(self) -> None:
        response = Client().get(f"/{TEST_KEY}.txt")
        self.assertEqual(response.status_code, 404)

    @override_settings(
        INDEXNOW_KEY=TEST_KEY,
        ALLOWED_HOSTS=["datatalks.club", "dev.datatalks.club", "testserver"],
        NOINDEX=True,
        APEX_CUTOVER_ENABLED=True,
    )
    def test_apex_cutover_serves_key_without_noindex_and_keeps_robots_unchanged(self) -> None:
        client = Client()
        apex_response = client.get(f"/{TEST_KEY}.txt", HTTP_HOST="datatalks.club", secure=True)
        self.assertEqual(apex_response.status_code, 200)
        self.assertEqual(apex_response.content.decode("utf-8"), TEST_KEY)
        self.assertNotIn("X-Robots-Tag", apex_response)

        dev_response = client.get(f"/{TEST_KEY}.txt", HTTP_HOST="dev.datatalks.club", secure=True)
        self.assertEqual(dev_response.status_code, 200)
        self.assertEqual(dev_response["X-Robots-Tag"], "noindex, nofollow")

        robots = client.get("/robots.txt", HTTP_HOST="datatalks.club", secure=True)
        self.assertEqual(robots.status_code, 200)
        self.assertIn("Sitemap: https://datatalks.club/sitemap.xml", robots.content.decode("utf-8"))


class IndexNowSitemapAndPingTests(TestCase):
    def test_parse_and_collect_sitemap_includes_academy_and_overview_pdfs(self) -> None:
        pages = {
            "https://datatalks.club/sitemap.xml": (200, SITEMAP_INDEX_XML),
            "https://datatalks.club/sitemaps/academy.xml": (200, ACADEMY_SITEMAP_XML),
            "https://datatalks.club/sitemaps/blog.xml": (200, BLOG_SITEMAP_V1_XML),
        }

        def fetcher(url: str, _timeout: float) -> tuple[int, bytes]:
            return pages[url]

        children, entries = parse_sitemap_xml(SITEMAP_INDEX_XML)
        self.assertEqual(len(children), 3)
        self.assertEqual(entries, [])

        collected = collect_sitemap_urls(
            "https://datatalks.club/sitemap.xml",
            allowed_host="datatalks.club",
            fetcher=fetcher,
        )
        self.assertIn("https://datatalks.club/academy/", collected)
        self.assertIn("https://datatalks.club/academy/ai-engineering/overview.pdf", collected)
        self.assertIn("https://datatalks.club/academy/ai-engineering/overview-de.pdf", collected)
        self.assertIn("https://datatalks.club/academy/agentic-engineering/overview.pdf", collected)
        self.assertIn(
            "https://datatalks.club/academy/agentic-engineering/overview-de.pdf", collected
        )
        self.assertEqual(collected["https://datatalks.club/blog/first.html"], "2026-12-01")
        self.assertEqual(len(collected), 8)

    def test_diff_urls_detects_new_and_updated_lastmod(self) -> None:
        previous = {
            "https://datatalks.club/academy/": "",
            "https://datatalks.club/blog/first.html": "2026-12-01",
            "https://datatalks.club/blog/second.html": "2026-12-02",
        }
        current = {
            "https://datatalks.club/academy/": "",
            "https://datatalks.club/blog/first.html": "2026-12-01",
            "https://datatalks.club/blog/second.html": "2026-12-07",
            "https://datatalks.club/blog/third.html": "2026-12-07",
        }
        self.assertEqual(
            diff_urls(current, previous),
            [
                "https://datatalks.club/blog/second.html",
                "https://datatalks.club/blog/third.html",
            ],
        )

    @override_settings(INDEXNOW_KEY=TEST_KEY, CANONICAL_ORIGIN="https://datatalks.club")
    def test_ping_is_idempotent_and_diffs_subsequent_changes(self) -> None:
        blog_xml = [BLOG_SITEMAP_V1_XML]
        posted: list[dict] = []

        def fetcher(url: str, _timeout: float) -> tuple[int, bytes]:
            if url.endswith("/sitemap.xml"):
                return 200, SITEMAP_INDEX_XML
            if url.endswith("/sitemaps/academy.xml"):
                return 200, ACADEMY_SITEMAP_XML
            if url.endswith("/sitemaps/blog.xml"):
                return 200, blog_xml[0]
            return 404, b""

        def poster(
            url: str, payload: bytes, _headers: dict[str, str], _timeout: float
        ) -> tuple[int, str]:
            self.assertEqual(url, "https://api.indexnow.org/indexnow")
            posted.append(json.loads(payload.decode("utf-8")))
            return 200, ""

        # First ping: submits all 8 URLs including academy pages & overview PDFs.
        first = ping_indexnow(fetcher=fetcher, poster=poster)
        self.assertEqual(first.status, "submitted")
        self.assertEqual(first.http_statuses, (200,))
        self.assertEqual(first.submitted_count, 8)
        self.assertEqual(len(posted), 1)
        self.assertEqual(posted[0]["host"], "datatalks.club")
        self.assertEqual(posted[0]["key"], TEST_KEY)
        self.assertEqual(posted[0]["keyLocation"], f"https://datatalks.club/{TEST_KEY}.txt")
        self.assertIn(
            "https://datatalks.club/academy/ai-engineering/overview.pdf",
            posted[0]["urlList"],
        )

        # Second ping with no sitemap changes: idempotent noop, zero POSTs.
        second = ping_indexnow(fetcher=fetcher, poster=poster)
        self.assertEqual(second.status, "noop")
        self.assertEqual(len(posted), 1)

        # Third ping with 1 updated lastmod and 1 new URL: submits only those 2.
        blog_xml[0] = BLOG_SITEMAP_V2_XML
        third = ping_indexnow(fetcher=fetcher, poster=poster)
        self.assertEqual(third.status, "submitted")
        self.assertEqual(third.submitted_count, 2)
        self.assertEqual(len(posted), 2)
        self.assertEqual(
            posted[1]["urlList"],
            [
                "https://datatalks.club/blog/second.html",
                "https://datatalks.club/blog/third.html",
            ],
        )

        state = IndexNowPingState.objects.get(host="datatalks.club")
        self.assertEqual(state.last_http_status, 200)
        self.assertEqual(state.last_url_count, 2)
        self.assertEqual(len(state.url_lastmods), 9)

    @override_settings(INDEXNOW_KEY=TEST_KEY, CANONICAL_ORIGIN="https://datatalks.club")
    def test_ping_batches_over_ten_thousand_urls(self) -> None:
        total = MAX_URLS_PER_BATCH + 5
        url_xml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
            + "".join(f"<url><loc>https://datatalks.club/p/{i}</loc></url>" for i in range(total))
            + "</urlset>"
        ).encode("utf-8")
        batch_sizes: list[int] = []

        def fetcher(_url: str, _timeout: float) -> tuple[int, bytes]:
            return 200, url_xml

        def poster(
            _url: str, payload: bytes, _headers: dict[str, str], _timeout: float
        ) -> tuple[int, str]:
            body = json.loads(payload.decode("utf-8"))
            batch_sizes.append(len(body["urlList"]))
            return 202, ""

        result = ping_indexnow(fetcher=fetcher, poster=poster)
        self.assertEqual(result.status, "submitted")
        self.assertEqual(result.http_statuses, (202, 202))
        self.assertEqual(batch_sizes, [MAX_URLS_PER_BATCH, 5])

    @override_settings(INDEXNOW_KEY=TEST_KEY, CANONICAL_ORIGIN="https://datatalks.club")
    def test_ping_logs_failure_without_raising_or_recording_failed_urls(self) -> None:
        def fetcher(url: str, _timeout: float) -> tuple[int, bytes]:
            if url.endswith("/sitemap.xml"):
                return 200, ACADEMY_SITEMAP_XML
            return 404, b""

        def poster(
            _url: str, _payload: bytes, _headers: dict[str, str], _timeout: float
        ) -> tuple[int, str]:
            return 422, "Invalid key"

        result = ping_indexnow(fetcher=fetcher, poster=poster)
        self.assertEqual(result.status, "error")
        self.assertEqual(result.http_statuses, (422,))
        self.assertEqual(result.submitted_count, 0)
        self.assertFalse(IndexNowPingState.objects.filter(host="datatalks.club").exists())

    def test_wait_for_key_file_retries_until_200(self) -> None:
        responses = iter([(404, b"not found"), (200, TEST_KEY.encode("utf-8"))])

        def fetcher(_url: str, _timeout: float) -> tuple[int, bytes]:
            return next(responses)

        self.assertTrue(
            wait_for_key_file(
                f"https://datatalks.club/{TEST_KEY}.txt",
                TEST_KEY,
                timeout_seconds=10.0,
                interval_seconds=0.0,
                fetcher=fetcher,
                sleep_fn=lambda _s: None,
            )
        )

    @override_settings(INDEXNOW_KEY=TEST_KEY, APEX_CUTOVER_ENABLED=False)
    def test_management_command_skips_when_apex_cutover_disabled(self) -> None:
        stdout = StringIO()
        call_command("indexnow_ping", stdout=stdout)
        self.assertIn("skipped", stdout.getvalue())

    @override_settings(INDEXNOW_KEY=TEST_KEY, APEX_CUTOVER_ENABLED=True)
    def test_management_command_is_non_fatal_by_default_and_strict_optional(self) -> None:
        with patch("core.management.commands.indexnow_ping.ping_indexnow") as mock_ping:
            from core.indexnow import PingResult

            mock_ping.return_value = PingResult(status="error", error="upstream 503")
            stderr = StringIO()
            call_command("indexnow_ping", stderr=stderr)
            self.assertIn("non-fatal", stderr.getvalue())

            with self.assertRaises(CommandError):
                call_command("indexnow_ping", "--strict", stderr=StringIO())
