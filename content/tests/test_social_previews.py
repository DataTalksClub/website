"""Every public page type carries a full link preview (og + twitter large image)."""

from __future__ import annotations

import re

from community_base.events.models import Event
from django.template import Context
from django.test import TestCase

from core.templatetags.seo import social_image

PAGE = Context({"canonical_url": "https://datatalks.club/x"})
HOME_CARD = re.compile(r"https://datatalks\.club/social/home/[0-9a-f]{20}\.png")


class SocialImageTagTests(TestCase):
    def test_empty_value_uses_the_in_app_home_card(self) -> None:
        html = str(social_image(PAGE, ""))
        self.assertIn('content="summary_large_image"', html)
        self.assertRegex(html, rf'og:image" content="{HOME_CARD.pattern}"')
        self.assertIn('og:image:width" content="1200"', html)
        self.assertIn('og:image:height" content="630"', html)
        self.assertRegex(html, rf'twitter:image" content="{HOME_CARD.pattern}"')

    def test_own_picture_is_kept_and_made_absolute(self) -> None:
        html = str(social_image(PAGE, "/wiki/assets/og-default.png", alt="A <talk>"))
        self.assertIn("https://datatalks.club/wiki/assets/og-default.png", html)
        self.assertNotRegex(html, HOME_CARD)
        self.assertNotIn("og:image:width", html)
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


class LegacyEventSocialPngTests(TestCase):
    """``/events/<id>/social.png`` (the banner composite, live for a few hours)
    now leads to the event's in-app card, so links that unfurled with it work."""

    @classmethod
    def setUpTestData(cls) -> None:
        from test_support.reference_data import load_reviewed_reference_data

        load_reviewed_reference_data()

    def test_the_old_png_url_redirects_to_the_in_app_card(self) -> None:
        event = Event.objects.order_by("public_id").first()
        assert event is not None
        response = self.client.get(f"/events/{event.public_id}/social.png")
        self.assertEqual(response.status_code, 302)
        self.assertRegex(
            response["Location"], rf"^/events/{event.public_id}/social/[0-9a-f]{{20}}\.png$"
        )

    def test_an_unknown_event_is_a_404(self) -> None:
        self.assertEqual(self.client.get("/events/999999/social.png").status_code, 404)
