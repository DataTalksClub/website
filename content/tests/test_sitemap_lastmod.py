"""Sitemap lastmod is the content's last change; transcripts are listed (intake a76a3764)."""

from __future__ import annotations

import re
from datetime import UTC

from community_base.events.models import Event
from django.test import TestCase, override_settings
from django.utils import timezone

from content import catalogue
from content.models import SyncedDocument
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
    def _synced_stamps(self, prefix: str) -> dict[str, str]:
        return {
            path: _stamp(updated_at)
            for path, updated_at in SyncedDocument.objects.filter(
                source__is_enabled=True, is_published=True, public_path__startswith=prefix
            ).values_list("public_path", "updated_at")
        }

    def test_people_and_books_carry_their_row_change_and_the_hub_the_newest(self) -> None:
        for section, hub in (("people", "/people"), ("books", "/books")):
            with self.subTest(section=section):
                entries = _entries(self.client, section)
                stamps = self._synced_stamps(f"{hub}/")
                listed = {path: stamps[path] for path in entries if path in stamps}
                self.assertTrue(listed, f"no synced {section} rows in the test catalogue")
                for path, stamp in listed.items():
                    self.assertEqual(entries[path], stamp, path)
                self.assertEqual(entries[hub], max(listed.values()))

    def test_podcast_lists_transcripts_with_the_episode_change(self) -> None:
        entries = _entries(self.client, "podcast")
        with_transcript = [
            str(record["public_path"]).rstrip("/")
            for record in catalogue.podcasts()
            if record.get("has_transcript")
        ]
        self.assertTrue(with_transcript, "the test catalogue has no episode with a transcript")
        stamps = self._synced_stamps("/podcast/")
        for episode in with_transcript:
            with self.subTest(episode=episode):
                self.assertIn(f"{episode}/transcript", entries)
                if episode in stamps:
                    self.assertEqual(entries[f"{episode}/transcript"], stamps[episode])
                    self.assertEqual(entries[episode], stamps[episode])
        without = [
            str(record["public_path"]).rstrip("/")
            for record in catalogue.podcasts()
            if not record.get("has_transcript")
        ]
        for episode in without:
            self.assertNotIn(f"{episode}/transcript", entries)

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
