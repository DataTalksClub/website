"""Every public page type carries a full link preview (og + twitter large image)."""

from __future__ import annotations

import io
import re
from unittest.mock import patch

from community_base.events.models import Event
from django.template import Context
from django.test import TestCase
from PIL import Image

from content import public_views
from content.social_card import HEIGHT, WIDTH, compose_social_card
from core.templatetags.seo import DEFAULT_SOCIAL_IMAGE_PATH, social_image


def _png(width: int, height: int) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (width, height), (200, 40, 40)).save(buffer, format="PNG")
    return buffer.getvalue()


class SocialCardTests(TestCase):
    def test_square_and_wide_sources_become_1200_by_630(self) -> None:
        for size in ((1000, 1000), (940, 550), (3000, 200)):
            with self.subTest(size=size):
                card = Image.open(io.BytesIO(compose_social_card(_png(*size))))
                self.assertEqual(card.size, (WIDTH, HEIGHT))

    def test_the_source_picture_is_kept_whole_in_the_centre(self) -> None:
        card = Image.open(io.BytesIO(compose_social_card(_png(1000, 1000)))).convert("RGB")
        self.assertEqual(card.getpixel((600, 315)), (200, 40, 40))


class SocialImageTagTests(TestCase):
    def test_empty_value_uses_the_branded_default(self) -> None:
        html = str(social_image(Context({"canonical_url": "https://datatalks.club/x"}), ""))
        self.assertIn('content="summary_large_image"', html)
        self.assertIn(DEFAULT_SOCIAL_IMAGE_PATH, html)
        self.assertRegex(html, r'og:image" content="https://')
        self.assertIn('og:image:width" content="1200"', html)
        self.assertRegex(html, r'twitter:image" content="https://')

    def test_own_picture_is_kept_and_made_absolute(self) -> None:
        html = str(
            social_image(
                Context({"canonical_url": "https://datatalks.club/x"}),
                "/events/7/social.png",
                alt="A <talk>",
            )
        )
        self.assertIn("/events/7/social.png", html)
        self.assertNotIn(DEFAULT_SOCIAL_IMAGE_PATH, html)
        self.assertIn("A &lt;talk&gt;", html)


class PublicPagesCarryPreviewTests(TestCase):
    def _meta(self, path: str) -> dict[str, str]:
        response = self.client.get(path, follow=True)
        self.assertEqual(response.status_code, 200, path)
        html = response.content.decode()
        found: dict[str, str] = {}
        for tag in re.findall(r"<meta\s[^>]*>", html):
            key = re.search(r'(?:property|name)="((?:og|twitter):[^"]+)"', tag)
            value = re.search(r'content="([^"]*)"', tag)
            if key and value:
                found[key.group(1)] = value.group(1)
        return found

    def test_index_pages_have_a_complete_preview(self) -> None:
        for path in ("/", "/events", "/courses", "/blog", "/podcast"):
            meta = self._meta(path)
            with self.subTest(path=path):
                for key in ("og:title", "og:description", "og:url", "og:image", "twitter:image"):
                    self.assertTrue(meta.get(key), key)
                self.assertEqual(meta["twitter:card"], "summary_large_image")
                self.assertTrue(meta["og:image"].startswith("https://"), meta["og:image"])


class EventSocialRouteTests(TestCase):
    @classmethod
    def setUpTestData(cls) -> None:
        from test_support.reference_data import load_reviewed_reference_data

        load_reviewed_reference_data()

    def test_event_social_card_is_1200_by_630_from_the_stored_banner(self) -> None:
        from event_registrants.models import EventOperatorConfig
        from events.identity import resolve_public_id

        event = Event.objects.order_by("public_id").first()
        assert event is not None
        EventOperatorConfig.objects.update_or_create(
            event=resolve_public_id(str(event.public_id)),
            defaults={"banner_image": _png(1000, 1000), "banner_content_type": "image/png"},
        )
        response = self.client.get(f"/events/{event.public_id}/social.png")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "image/png")
        self.assertEqual(Image.open(io.BytesIO(response.content)).size, (1200, 630))

    def test_event_without_a_banner_has_no_social_card(self) -> None:
        self.assertEqual(self.client.get("/events/999999/social.png").status_code, 404)


class PodcastSocialFallbackTests(TestCase):
    def test_an_episode_cover_becomes_the_social_card(self) -> None:
        record = {"slug": "ep", "media_available": True, "image_path": "/images/podcast/ep.jpg"}
        with (
            patch.object(public_views.catalogue, "podcasts", lambda: [record]),
            patch.object(public_views.catalogue, "media_at", lambda path: {"path": path}),
            patch.object(public_views, "media_store", lambda: None),
            patch.object(public_views, "read_media_object", lambda store, media: _png(940, 550)),
        ):
            payload = public_views._episode_social_fallback("ep")
        assert payload is not None
        self.assertEqual(Image.open(io.BytesIO(payload)).size, (1200, 630))

    def test_unknown_episode_has_no_fallback(self) -> None:
        self.assertIsNone(public_views._episode_social_fallback("no-such-episode"))
        self.assertEqual(self.client.get("/podcast/no-such-episode/social").status_code, 404)
