"""``/welcome``: the page a newly confirmed member lands on (intake 10fa7906).

It draws the community rules from the one shared include /slack draws (no
second copy of any rule), offers copy-ready membership lines for a website, a
GitHub profile README and LinkedIn, and has one primary action.  The signup
follow-ups link to it: the onboarding result page and the follow-up emails.
"""

from __future__ import annotations

from pathlib import Path

from django.conf import settings
from django.test import TestCase
from django.urls import reverse

from test_support.css_rules import foreign_stylesheets, links_the_design_system

ROOT = Path(settings.BASE_DIR)
RULES = (
    "Be respectful and human",
    "Ask in public channels",
    "Promote in the right place",
    "Protect the community",
)


class WelcomePageTests(TestCase):
    def setUp(self) -> None:
        self.response = self.client.get(reverse("welcome"))
        self.assertEqual(self.response.status_code, 200)
        self.body = self.response.content.decode()

    def test_the_page_lives_at_slashless_welcome_and_the_slash_form_redirects(self) -> None:
        self.assertEqual(reverse("welcome"), "/welcome")
        redirect = self.client.get("/welcome/")
        self.assertEqual(redirect.status_code, 301)
        self.assertEqual(redirect["Location"], "/welcome")

    def test_the_page_uses_the_design_system_and_one_stylesheet(self) -> None:
        self.assertEqual(self.body.count("<style>"), 1)
        self.assertTrue(links_the_design_system(self.body))
        self.assertEqual(foreign_stylesheets(self.body), [])
        self.assertIn('<link rel="canonical" href="https://datatalks.club/welcome">', self.body)

    def test_the_rules_are_the_shared_slack_rules_with_their_source_links(self) -> None:
        self.assertIn('id="welcome-rules-heading">Community rules</h2>', self.body)
        for text in RULES:
            with self.subTest(text=text):
                self.assertIn(text, self.body)
        # Cited, not restated: the full guidelines, every guideline page, and
        # the Slack page's rules.
        for doc_path in (
            "general/guidelines/",
            "general/guidelines/code-of-conduct/",
            "general/guidelines/discussions/",
            "general/guidelines/asking-for-help/",
            "general/guidelines/promotion/",
            "general/guidelines/ai-usage/",
        ):
            with self.subTest(doc_path=doc_path):
                guidelines = reverse("docs-page", args=[doc_path])
                self.assertIn(f'href="{guidelines}"', self.body)
        self.assertIn(f'href="{reverse("slack")}#slack-rules-heading"', self.body)
        # Written once: neither page template spells a rule itself.
        for template in ("templates/review/welcome.html", "templates/review/slack.html"):
            source = (ROOT / template).read_text(encoding="utf-8")
            with self.subTest(template=template):
                self.assertIn('{% include "review/_community_rules.html" %}', source)
                for text in RULES:
                    self.assertNotIn(text, source)

    def test_the_page_has_one_primary_action_joining_slack(self) -> None:
        main = self.body[self.body.index("<main") : self.body.index("</main>")]
        self.assertEqual(main.count("cta-primary"), 1)
        self.assertIn(f'href="{reverse("community-slack-entry")}"', main)
        self.assertIn("Join DataTalks.Club Slack", main)

    def test_membership_uses_the_community_badge_for_website_github_and_linkedin(self) -> None:
        self.assertIn("Show that you're a member", self.body)
        svg = "https://datatalks.club/images/badges/dtc-community-member.svg"
        png = "https://datatalks.club/images/badges/dtc-community-member.png"
        self.assertIn(
            f'&lt;a href="https://datatalks.club/"&gt;&lt;img src="{svg}"',
            self.body,
        )
        self.assertIn(
            f"[![I'm learning at DataTalks.Club]({png})](https://datatalks.club/)", self.body
        )
        self.assertIn("Member of the DataTalks.Club community: https://datatalks.club/", self.body)
        self.assertIn(f'href="{reverse("community-badge")}"', self.body)
        for anchor in ("member-website", "member-github", "member-linkedin"):
            with self.subTest(anchor=anchor):
                self.assertIn(f'id="{anchor}"', self.body)

    def test_the_page_carries_no_account_data(self) -> None:
        self.assertNotIn("csrfmiddlewaretoken", self.body)


class WelcomeLinksTests(TestCase):
    def test_signup_follow_up_emails_link_to_welcome(self) -> None:
        for name in (
            "onboarding-completed",
            "course-registered",
            "event-registration-confirmed",
            "slack-access",
        ):
            source = (ROOT / "email_templates" / f"{name}.md").read_text(encoding="utf-8")
            with self.subTest(template=name):
                self.assertIn("[Read the community rules]({{ site_url }}/welcome)", source)

    def test_the_onboarding_result_page_links_to_welcome(self) -> None:
        source = (ROOT / "onboarding/templates/onboarding/done.html").read_text(encoding="utf-8")
        self.assertIn("{% url 'welcome' %}", source)
