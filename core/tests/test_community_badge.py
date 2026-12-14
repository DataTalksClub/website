from django.conf import settings
from django.test import TestCase
from django.urls import reverse


class CommunityBadgeTests(TestCase):
    def test_page_offers_html_and_markdown_snippets_without_rel(self) -> None:
        response = self.client.get(reverse("community-badge"))
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        self.assertIn('href="https://datatalks.club/"', html)
        self.assertIn("https://datatalks.club/images/badges/dtc-community-member.svg", html)
        self.assertIn("](https://datatalks.club/)", html)
        snippets = html.split('id="badge-html"')[1].split("</code>")[0]
        self.assertNotIn("nofollow", snippets)
        self.assertNotIn("rel=", html.split('id="badge-html"')[1].split("</code>")[0])

    def test_badge_files_are_hosted_in_the_root_static_tree(self) -> None:
        root = settings.WHITENOISE_ROOT / "images" / "badges"
        self.assertIn(b"<svg", (root / "dtc-community-member.svg").read_bytes())
        self.assertTrue((root / "dtc-community-member.png").read_bytes().startswith(b"\x89PNG"))

    def test_trailing_slash_redirects(self) -> None:
        self.assertEqual(self.client.get("/badge/").status_code, 301)
