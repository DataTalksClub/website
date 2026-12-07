"""Podcast episode pictures: the stored off-site variants are served; on-site cards draw HTML."""

from __future__ import annotations

import re
from pathlib import Path
from unittest.mock import patch

from django.test import TestCase

from content import catalogue, podcast_hub
from content.models import PodcastEpisodePicture

PNG = b"\x89PNG\r\n\x1a\n" + b"picture-bytes"
SLUG = "synthetic-episode-one"


def _episode() -> dict:
    record = catalogue.podcast(SLUG)
    assert record is not None
    return record


def _store(variant: str, slug: str = SLUG) -> None:
    PodcastEpisodePicture.objects.create(episode_slug=slug, variant=variant, image=PNG)


class EpisodePictureRouteTests(TestCase):
    def test_each_stored_variant_is_served_at_its_route(self) -> None:
        for variant, route in (("card", "picture"), ("poster", "poster")):
            _store(variant)
            response = self.client.get(f"/podcast/{SLUG}/{route}")
            with self.subTest(route=route):
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response["Content-Type"], "image/png")
                self.assertEqual(response.content, PNG)

    def test_the_social_route_is_the_in_app_card_not_a_stored_picture(self) -> None:
        # t4294u/t4295u: /podcast/<slug>/social redirects to the in-app card's
        # digest URL (content.social_images); a stored "social" variant is unused.
        _store("social")
        response = self.client.get(f"/podcast/{SLUG}/social")
        self.assertEqual(response.status_code, 302)
        self.assertRegex(response["Location"], rf"^/podcast/{SLUG}/social/[0-9a-f]{{20}}\.png$")

    def test_a_missing_picture_is_a_not_found(self) -> None:
        self.assertEqual(self.client.get(f"/podcast/{SLUG}/picture").status_code, 404)

    def test_the_route_is_read_only(self) -> None:
        _store("card")
        self.assertEqual(self.client.post(f"/podcast/{SLUG}/picture").status_code, 405)


class EpisodeCardPictureTests(TestCase):
    """The card's picture is the speaker tile drawn in HTML, never a stored image."""

    def _card_html(self, record: dict) -> str:
        from django.template.loader import render_to_string

        return render_to_string(
            "public/_podcast_episode_card.html", {"item": podcast_hub.hub_episode(record)}
        )

    def test_the_card_draws_the_tile_from_the_episode_title_and_guests(self) -> None:
        record = _episode()
        html = self._card_html(record)
        tile = html[html.index('class="event-item-thumb event-art') :]
        self.assertIn("event-art-tile event-art-podcast", tile)
        self.assertIn('<span class="event-art-pill">podcast</span>', tile)
        self.assertIn(f">{record['title']}</p>", tile)
        for guest in podcast_hub.hub_episode(record).people:
            self.assertIn(f">{guest.name}</b>", tile)
        # An episode is listened to later, so its tile carries no date line.
        self.assertNotIn("event-art-when", tile)

    def test_a_stored_picture_or_event_banner_never_drives_the_card(self) -> None:
        # Legacy pictures stay at the import boundary: the card reads no
        # stored card picture and no dated event banner, even when both exist.
        _store("card")
        record = {**_episode(), "image_path": "/images/podcast/x.jpg", "media_available": True}
        event = {
            "type": "podcast",
            "season": record["season"],
            "episode": record["episode"],
            "title": record["title"],
            "starts_at": "2026-01-05T10:00:00+00:00",
            "has_uploaded_banner": True,
            "public_id": 7,
        }
        podcast_hub._cached_event_index.cache_clear()
        podcast_hub._EVENT_INDEX_STAMP_CACHE.clear()
        self.addCleanup(podcast_hub._cached_event_index.cache_clear)
        self.addCleanup(podcast_hub._EVENT_INDEX_STAMP_CACHE.clear)
        with patch("content.podcast_hub._podcast_event_records", return_value=(event,)):
            html = self._card_html(record)
        for stored in (f"/podcast/{SLUG}/picture", "/events/7/banner", "/images/podcast/x.jpg"):
            self.assertNotIn(stored, html)

    def test_a_renamed_episode_shows_its_new_title_at_once(self) -> None:
        record = {**_episode(), "title": "A Freshly Renamed Episode"}
        self.assertIn(">A Freshly Renamed Episode</p>", self._card_html(record))


class EpisodePagePictureTests(TestCase):
    def test_the_social_image_is_the_in_app_card_and_the_page_draws_none(self) -> None:
        # 2026-11-26 owner review: the page draws no poster or card picture;
        # the guest's chip in the head is its one picture.  The link preview
        # is the episode's in-app card (t4294u), not a stored picture.
        record = {**_episode(), "image_path": "/images/podcast/old.jpg", "media_available": True}
        _store("card")
        _store("poster")
        _store("social")
        with patch("content.catalogue.podcasts", return_value=(record,)):
            body = self.client.get(record["public_path"]).content.decode()
        card = rf"[^\"]*/podcast/{SLUG}/social/[0-9a-f]{{20}}\.png"
        self.assertRegex(body, rf'property="og:image" content="{card}"')
        self.assertRegex(body, rf'name="twitter:image" content="{card}"')
        page = body.split("</head>", 1)[1]
        for variant in ("poster", "picture", "card", "social"):
            self.assertNotIn(f"/podcast/{SLUG}/{variant}", page)
        self.assertNotIn("/images/podcast/old.jpg", body)
        main = page[page.index("<main") : page.index("</main>")]
        hero = main[: main.index("episode-read")]
        for image in re.findall(r"<img\b[^>]*>", hero):
            self.assertIn("person-chip-portrait", image)


class ImportEpisodePicturesTests(TestCase):
    def test_import_stores_each_file_under_its_variant_and_replays_in_place(self) -> None:
        import tempfile

        from scripts.prod.import_podcast_episode_pictures import run

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in (f"{SLUG}.png", f"{SLUG}-yt.png", f"{SLUG}-og.png"):
                (root / name).write_bytes(PNG)
            first = run(path=root)
            second = run(path=root)
        self.assertEqual(first["by_variant"], {"card": 1, "poster": 1, "social": 1})
        self.assertEqual((first["created"], second["created"], second["updated"]), (3, 0, 3))
        self.assertEqual(
            set(PodcastEpisodePicture.objects.values_list("variant", flat=True)),
            {"card", "poster", "social"},
        )

    def test_import_refuses_a_slug_that_is_not_a_published_episode(self) -> None:
        import tempfile

        from scripts.prod.import_podcast_episode_pictures import EpisodePictureImportFailure, run

        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / "no-such-episode.png").write_bytes(PNG)
            with self.assertRaises(EpisodePictureImportFailure):
                run(path=Path(directory))
        self.assertFalse(PodcastEpisodePicture.objects.exists())
