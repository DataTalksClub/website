"""Sitemap lastmod is the content's last change; transcripts are listed (intake a76a3764)."""

from __future__ import annotations

import re
from datetime import UTC

from community_base.events.models import Event
from community_base.knowledge_base.models import KnowledgeBasePage
from django.test import TestCase, override_settings
from django.utils import timezone

from content import catalogue
from events.tests.cohort_fixtures import make_event

ORIGIN = "https://datatalks.club"
_URL = re.compile(r"<url><loc>([^<]+)</loc>(?:<lastmod>([^<]+)</lastmod>)?</url>")


def _entries(client, section: str) -> dict[str, str]:
    response = client.get(f"/sitemaps/{section}.xml")
    assert response.status_code == 200
    return {
        loc.removeprefix(ORIGIN): lastmod or ""
        for loc, lastmod in _URL.findall(response.content.decode())
    }


def _stamp(value) -> str:
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S+00:00")


@override_settings(NOINDEX=False)
class SitemapLastmodTests(TestCase):
    def test_imported_editorial_pages_omit_row_write_and_publication_dates(self) -> None:
        for section in ("people", "books", "podcast"):
            with self.subTest(section=section):
                hub = f"/{section}"
                entries = _entries(self.client, section)
                self.assertIn(hub, entries)
                self.assertTrue(any(path.startswith(f"{hub}/") for path in entries))
                self.assertTrue(all(not stamp for stamp in entries.values()))

    def test_podcast_lists_transcripts_without_borrowing_episode_dates(self) -> None:
        entries = _entries(self.client, "podcast")
        with_transcript = [
            str(record["public_path"]).rstrip("/")
            for record in catalogue.podcasts()
            if record.get("has_transcript")
        ]
        self.assertTrue(with_transcript, "the test catalogue has no episode with a transcript")
        for episode in with_transcript:
            with self.subTest(episode=episode):
                self.assertEqual(entries[f"{episode}/transcript"], "")
        without = [
            str(record["public_path"]).rstrip("/")
            for record in catalogue.podcasts()
            if not record.get("has_transcript")
        ]
        for episode in without:
            self.assertNotIn(f"{episode}/transcript", entries)

    def test_wiki_uses_article_manifest_dates_and_docs_omit_bulk_write_dates(self) -> None:
        wiki_page = KnowledgeBasePage.objects.filter(section="wiki", status="published").first()
        assert wiki_page is not None
        wiki_page.record["last_updated"] = "2026-09-11"
        wiki_page.save()
        wiki_entries = _entries(self.client, "wiki")
        self.assertEqual(wiki_entries[wiki_page.get_absolute_url()], "2026-09-11")
        self.assertEqual(wiki_entries["/wiki"], "")
        self.assertTrue(any(not stamp for path, stamp in wiki_entries.items() if path != "/wiki"))

        docs_entries = _entries(self.client, "docs")
        self.assertTrue(docs_entries)
        self.assertTrue(all(not stamp for stamp in docs_entries.values()))

    def test_event_lastmod_is_its_row_change_never_the_future_event_date(self) -> None:
        upcoming = make_event("A synthetic talk next month", days=30)
        entries = _entries(self.client, "events")
        now = _stamp(timezone.now())
        dated = {path: lastmod for path, lastmod in entries.items() if path.startswith("/events/")}
        self.assertTrue(dated)
        for path, lastmod in dated.items():
            with self.subTest(path=path):
                if path.count("/") == 3:  # /events/<id>/<slug>
                    self.assertRegex(lastmod, r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+00:00$")
                    self.assertLessEqual(lastmod, now)
        upcoming_paths = [
            path for path in dated if path.startswith(f"/events/{upcoming.public_id}/")
        ]
        self.assertEqual(len(upcoming_paths), 1)
        self.assertEqual(
            dated[upcoming_paths[0]],
            _stamp(Event.objects.get(pk=upcoming.pk).updated_at),
        )
        self.assertEqual(entries["/events"], max(v for k, v in dated.items() if k.count("/") == 3))
        # Series pages: the newest change among their events, never a future date.
        for path, lastmod in dated.items():
            if path.startswith("/events/series/"):
                self.assertLessEqual(lastmod, now, path)
