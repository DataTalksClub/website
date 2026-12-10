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

    def test_one_join_action_repeats_at_hero_middle_and_close(self) -> None:
        """One goal: the same primary button, same label and destination, three times."""

        # Signed out (the shared page): sign in to join, with account creation
        # as the secondary link, both returning to the join section
        # (intake 2955fb98, ac_revision 4).
        joins = re.findall(
            r'<a class="cta cta-primary interactive-lift" '
            r'href="/accounts/login/\?next=%2Fslack%3Fjoin%3D1%23join">Sign in to join Slack</a>',
            self.body,
        )
        self.assertEqual(
            self.body.count(
                'href="/accounts/signup/?next=%2Fslack%3Fjoin%3D1%23join">Create a free account</a>'
            ),
            len(joins),
        )
        # Hero and close always; the middle one sits under "Who's there",
        # which draws only when the survey record is published.
        self.assertGreaterEqual(len(joins), 2)
        main = self.body[self.body.index("<main") : self.body.index("</main>")]
        self.assertEqual(main.count("cta-primary"), len(joins))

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
            "Two ways to get approved",
            "high volume of spam and scam messages in DataTalks.Club Slack",
            "an endorsement process inspired by arXiv",
            "people who don't know a current member",
            "A Slack member vouches for you",
            "both accounts can be suspended",
            "You prove you own a verified LinkedIn profile",
        ):
            with self.subTest(text=text):
                self.assertIn(text, self.body)
        self.assertNotIn("airtable", self.body.lower())

    def _route_card(self, anchor: str) -> str:
        """The text of the approval card that carries ``id=anchor``."""

        match = re.search(
            r'<li class="card slack-benefit" id="' + anchor + r'">(.*?)</li>', self.body, re.S
        )
        self.assertIsNotNone(match, f"no approval card with id={anchor}")
        assert match is not None
        return " ".join(re.sub(r"<[^>]+>", " ", match.group(1)).split())

    def test_each_approval_route_is_a_linkable_card(self) -> None:
        """Emails and the request page link to /slack#member-vouch and #linkedin-verification."""

        section = self.body[self.body.index('id="slack-approval-heading"') :]
        for anchor in ("member-vouch", "linkedin-verification"):
            with self.subTest(anchor=anchor):
                self.assertEqual(self.body.count(f'id="{anchor}"'), 1)
                self.assertIn(f'id="{anchor}"', section)

    def test_the_vouch_card_explains_the_link_the_invitation_and_manual_addition(self) -> None:
        card = self._route_card("member-vouch")
        self.assertIn("A Slack member vouches for you", card)
        for text in (
            "copy your personal vouch link",
            "Send it to a Slack member or share it in a social post",
            "Your application answers stay private",
            "an eligible member vouches for you",
            "single-use invitation valid for 24 hours",
            "If the invitation expires unused",
            "Request manual addition",
        ):
            with self.subTest(text=text):
                self.assertIn(text, card)

    def test_the_linkedin_card_explains_every_check_the_review_makes(self) -> None:
        card = escape(self._route_card("linkedin-verification"))
        self.assertIn("You prove you own a verified LinkedIn profile", card)
        for text in (
            "identity verification badge",
            "set the audience to Anyone",
            "@DataTalksClub",
            "official DataTalksClub company page",
            "https://datatalks.club/slack",
            "exact verification code on the last line",
            "paste the URL of your actual post",
            "We review posts daily",
            "You can delete yours after your request is approved",
        ):
            with self.subTest(text=text):
                self.assertIn(escape(text), card)

    def test_the_three_joining_steps_render(self) -> None:
        for step in self.page["steps"]:
            self.assertIn(escape(step["title"]), self.body)
        self.assertIn('<ol class="steps steps-count-3" role="list">', self.body)
        self.assertEqual(self.body.count('<li class="steps-item">'), 3)

    def test_the_page_has_no_faq_and_no_faq_structured_data(self) -> None:
        """The FAQ section is gone; its one unique answer is a line under the steps."""

        self.assertNotIn("faq-list", self.body)
        self.assertNotIn("FAQPage", self.body)
        self.assertNotIn("Questions before you join", self.body)
        self.assertIn(
            '<a class="band-link" href="/community/slack/">'
            "check the options on your request page →</a>",
            self.body,
        )

    def test_the_page_draws_no_eyebrow(self) -> None:
        main = self.body[self.body.index("<main") : self.body.index("</main>")]
        self.assertNotIn("kicker", main)
        self.assertNotIn("mono-label", main)
