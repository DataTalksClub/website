"""The Slack landing page on the design system (issue #179).

`/slack` is one of the nine primary navigation entries and the community's own
front door, and it is the page the first shell copies quietly broke: five pages
lost the Slack link because each carried its own masthead.  The page now includes
the shared shell instead, so these tests pin what the rebuilt page must still
offer -- the hero, the benefits with their channels, the joining steps and the
one action it owns, all read from the page's own synced row -- next to
the design contract every page in the system carries.
"""

from __future__ import annotations

import json
import re
from typing import Any

from django.test import TestCase
from django.urls import reverse
from django.utils.html import escape

from content.models import SyncedDocument
from test_support.css_rules import foreign_stylesheets, links_the_design_system

RETIRED_ASSETS = (
    "/static/courses.css",
    "/static/core/site_shell.css",
    "/static/core/accessibility.css",
    "tailwindcss",
    "fontawesome",
)
TEMPLATE_SYNTAX = ("{#", "#}", "{%", "%}", "{{", "}}")


def _synthetic_page() -> dict[str, Any]:
    from test_support.reference_data import SLACK_PAGE

    page: dict[str, Any] = json.loads(SLACK_PAGE.read_text(encoding="utf-8"))["page"]
    return page


class SlackPageAbsentTests(TestCase):
    """The page is its database row, so a database without one has no page."""

    def test_the_page_is_absent_rather_than_empty_when_no_row_publishes_it(self) -> None:
        SyncedDocument.objects.filter(content_kind="slack_page").delete()

        self.assertEqual(self.client.get(reverse("slack")).status_code, 404)


class SlackPageTests(TestCase):
    def setUp(self) -> None:
        # The synced row the parser writes; the assertions read what it says
        # rather than restating it. Re-seed from empty so a page that hides in
        # the shared reference data cannot pass for the row's own presence.
        SyncedDocument.objects.filter(
            source__slug="dtc-content",
            content_kind__in=("podcast_platforms", "slack_page", "newsletter_page"),
        ).delete()
        from test_support.reference_data import load_synced_site_pages

        load_synced_site_pages()
        self.page = _synthetic_page()
        self.response = self.client.get(reverse("slack"))
        self.assertEqual(self.response.status_code, 200)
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
        """The regression that started the rebuild: a copied masthead loses links."""

        for partial in ("core/_site_shell_head.html", "core/_site_shell_foot.html"):
            self.assertTemplateUsed(self.response, partial)

    def test_the_page_leaks_no_unrendered_template_syntax(self) -> None:
        for token in TEMPLATE_SYNTAX:
            self.assertNotIn(token, self.body, token)

    def test_the_navigation_marks_slack_as_the_page_the_reader_is_on(self) -> None:
        self.assertRegex(
            self.body,
            r'href="' + re.escape(reverse("slack")) + r'"\s+aria-current="page"\s+>Slack</a>',
        )

    def test_the_hero_states_the_title_lead_proof_and_the_join_action(self) -> None:
        self.assertRegex(
            self.body, r"<h1>\s*" + re.escape(escape(str(self.page["title"]))) + r"\s*</h1>"
        )
        self.assertIn(escape(str(self.page["lead"])), self.body)
        self.assertIn(escape(str(self.page["proof"])), self.body)
        self.assertEqual(self.body.count("<h1"), 1)

    def test_one_join_action_repeats_at_hero_and_close(self) -> None:
        """One goal: the same primary button, same label and destination, twice."""

        # Signed out (the shared page): create an account to join, returning to
        # the join section (intake 2955fb98, ac_revision 4; intake beac9f0a
        # removed the hero's secondary sign-in: one primary action in both
        # the hero and the closing panel, and nothing repeats the action
        # under "How to join" (owner, 2026-12-11).
        joins = re.findall(
            r'<a class="cta cta-primary interactive-lift" '
            r'href="/accounts/signup/\?next=%2Fslack%3Fjoin%3D1%23join">Create a free account</a>',
            self.body,
        )
        sign_in = 'href="/accounts/login/?next=%2Fslack%3Fjoin%3D1%23join">Sign in</a>'
        # Hero and closing panel; no secondary sign in beside either button.
        self.assertEqual(len(joins), 2)
        self.assertNotIn(sign_in, self.body)
        main = self.body[self.body.index("<main") : self.body.index("</main>")]
        self.assertEqual(main.count("cta-primary"), len(joins))
        self.assertNotIn("slack-steps-actions", main)
        closing = main[main.index("slack-close-actions") :]
        self.assertIn("Create a free account", closing)
        self.assertNotIn("/accounts/login/", closing)

    def test_the_closing_panel_keeps_the_chapter_seam_between_sections(self) -> None:
        """The divider never overlaps the panel: it is the chapter section's
        own top border, and the panel lives inside that section."""

        main = self.body[self.body.index("<main") : self.body.index("</main>")]
        # The closing panel follows the rules chapter: the seam reads between
        # sections, never across content.
        self.assertLess(main.index("slack-rules-heading"), main.index("slack-close-heading"))
        match = re.search(
            r'<section class="slack-chapter page-chapter" '
            r'aria-labelledby="slack-close-heading">(.*?)</section>',
            main,
            re.S,
        )
        self.assertIsNotNone(match, "no closing chapter section holding the panel")
        assert match is not None
        closing = match.group(1)
        self.assertIn("slack-close-panel", closing)
        self.assertIn('id="slack-close-heading"', closing)
        # The seam itself is the shared `.page-chapter` rule in the design
        # system (pinned by the CSS guardrails); the page must not override it
        # away for the closing section or lift the panel over it.  The one
        # intentional exception is the full-bleed cream band
        # (`.slack-who + .slack-chapter`), which names no closing selector.
        style = re.search(r"<style>(.*?)</style>", self.body, re.S)
        self.assertIsNotNone(style, "no inline page stylesheet")
        assert style is not None
        rules = style.group(1)
        self.assertNotRegex(rules, r"slack-close[^{]*\{[^}]*border-top:\s*0")
        self.assertNotRegex(rules, r"slack-close[^{]*\{[^}]*padding-top:\s*0")
        self.assertNotRegex(rules, r"slack-close-panel[^{]*\{[^}]*margin-top:\s*-")
        self.assertNotRegex(rules, r"slack-chapter[^{]*\{[^}]*margin-top:\s*-")

    def test_every_benefit_channel_is_a_chip_holding_a_mono_literal(self) -> None:
        """A channel name is a literal, so it keeps the system's `.mono-code` voice."""

        channels = [channel for benefit in self.page["benefits"] for channel in benefit["channels"]]
        self.assertTrue(channels)
        for channel in channels:
            with self.subTest(channel=channel):
                self.assertIn(f'<code class="mono-code">{channel}</code>', self.body)
        self.assertEqual(self.body.count('class="chip chip-plain channel"'), len(channels))
        for benefit in self.page["benefits"]:
            self.assertIn(escape(benefit["title"]), self.body)

    def test_the_benefits_link_to_the_slack_guide_in_the_docs(self) -> None:
        guide = reverse("docs-page", args=["general/slack/"])
        self.assertEqual(guide, "/docs/general/slack/")
        self.assertIn(
            f'<a class="band-link slack-guide-link" href="{guide}">Read the Slack guide', self.body
        )

    def test_the_guide_is_the_only_link_under_the_benefits(self) -> None:
        self.assertEqual(self.body.count("slack-guide-link"), 1)
        self.assertNotIn("slack-communities", self.body)

    def test_the_page_explains_the_spam_context_and_both_approval_routes(self) -> None:
        """#670: the arXiv-style endorsement and the LinkedIn alternative, no new action."""

        for text in (
            "How to join",
            "Two ways to join",
            "high volume of spam and scam messages in DataTalks.Club Slack",
            "an endorsement process inspired by arXiv",
            "people who don't know anyone inside DataTalks.Club yet",
            "A Slack member vouches for you",
            "A verified LinkedIn profile",
        ):
            with self.subTest(text=text):
                self.assertIn(text, self.body)
        self.assertNotIn("airtable", self.body.lower())

    def _route_card_html(self, anchor: str) -> str:
        """The raw HTML of the approval card that carries ``id=anchor``."""

        match = re.search(
            r'<li class="card slack-benefit" id="' + anchor + r'">(.*?)</li>', self.body, re.S
        )
        self.assertIsNotNone(match, f"no approval card with id={anchor}")
        assert match is not None
        return match.group(1)

    def _route_card(self, anchor: str) -> str:
        """The text of the approval card that carries ``id=anchor``."""

        return " ".join(re.sub(r"<[^>]+>", " ", self._route_card_html(anchor)).split())

    def test_each_approval_route_is_a_linkable_card(self) -> None:
        """Emails and the request page link to /slack#member-vouch and #linkedin-verification."""

        section = self.body[self.body.index('id="slack-approval-heading"') :]
        for anchor in ("member-vouch", "linkedin-verification"):
            with self.subTest(anchor=anchor):
                self.assertEqual(self.body.count(f'id="{anchor}"'), 1)
                self.assertIn(f'id="{anchor}"', section)

    def test_the_vouch_card_summarises_vouching_and_links_to_docs(self) -> None:
        card_html = self._route_card_html("member-vouch")
        card = self._route_card("member-vouch")
        self.assertIn("A Slack member vouches for you", card)
        for text in (
            "somebody who's a part of the community, they can invite you",
            "personal vouch link that you can share with others",
            "Once another community member vouches for you, you will get an invite",
            "you can also ask for help on social media",
            "How vouching works →",
        ):
            with self.subTest(text=text):
                self.assertIn(text, card)
        vouch_doc = reverse("docs-page", args=["general/slack/vouching/"])
        self.assertEqual(vouch_doc, "/docs/general/slack/vouching/")
        self.assertIn(f'href="{vouch_doc}"', card_html)

    def test_the_linkedin_card_summarises_verification_and_links_to_docs(self) -> None:
        card_html = self._route_card_html("linkedin-verification")
        card = escape(self._route_card("linkedin-verification"))
        self.assertIn("A verified LinkedIn profile", card)
        for text in (
            "If you have a verified LinkedIn profile, you can use that to get inside the community",
            "You will get your personal code",
            "make a public post that mentions this code",
            "We review these posts once per day",
            "after you're invited, you can delete the post",
            "How LinkedIn verification works →",
        ):
            with self.subTest(text=text):
                self.assertIn(escape(text), card)
        linkedin_doc = reverse("docs-page", args=["general/slack/linkedin-verification/"])
        self.assertEqual(linkedin_doc, "/docs/general/slack/linkedin-verification/")
        self.assertIn(f'href="{linkedin_doc}"', card_html)

    def test_the_three_joining_steps_render(self) -> None:
        for step in self.page["steps"]:
            self.assertIn(escape(step["title"]), self.body)
        self.assertIn('<ol class="steps steps-count-3" role="list">', self.body)
        self.assertEqual(self.body.count('<li class="steps-item">'), 3)

    def test_the_page_has_no_faq_and_no_faq_structured_data(self) -> None:
        """The FAQ section is gone, and so is the action row that followed the steps."""

        self.assertNotIn("faq-list", self.body)
        self.assertNotIn("FAQPage", self.body)
        self.assertNotIn("Questions before you join", self.body)
        # An invitation that expired is handled where the one action lands, the
        # join section; no second copy of the action, or side door, sits under
        # the steps (owner, 2026-12-11).
        self.assertNotIn("Check your request", self.body)
        self.assertNotIn("Invite expired", self.body)

    def test_the_page_has_a_dedicated_slack_rules_section_linking_to_guidelines(self) -> None:
        self.assertIn('<h2 id="slack-rules-heading">Slack rules</h2>', self.body)
        for text in (
            "Be respectful and human",
            "Ask in public channels",
            "Promote in the right place",
            "Protect the community",
            "both accounts can be suspended",
        ):
            with self.subTest(text=text):
                self.assertIn(text, self.body)
        for doc_path in (
            "general/guidelines/",
            "general/guidelines/code-of-conduct/",
            "general/guidelines/asking-for-help/",
        ):
            with self.subTest(doc_path=doc_path):
                self.assertIn(f'href="{reverse("docs-page", args=[doc_path])}"', self.body)

    def test_the_page_draws_no_eyebrow(self) -> None:
        main = self.body[self.body.index("<main") : self.body.index("</main>")]
        self.assertNotIn("kicker", main)
        self.assertNotIn("mono-label", main)
