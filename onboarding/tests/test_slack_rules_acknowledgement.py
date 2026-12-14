"""The Slack join form's three mandatory community-rules checkboxes.

Synthetic accounts only. Each box links to an existing community doc; the
form is refused until all three are ticked, and the acknowledgement is stored
with its timestamp once the request is accepted.
"""

from allauth.account.models import EmailAddress
from django.contrib.auth import get_user_model
from django.test import TestCase

from slack_access.forms import RULES_DOCUMENT_PATHS, RULES_FIELD_NAMES
from slack_access.models import Application, RulesAcknowledgement

JOIN = "/slack?join=1"
PROFILE = {"about_me": "Synthetic bio", "public_profile_consent": "on"}
RULES = dict.fromkeys(RULES_FIELD_NAMES, "on")


class SlackRulesAcknowledgementTests(TestCase):
    def setUp(self):
        if self.client.get("/slack").status_code == 404:
            self.skipTest("The Slack landing record is not seeded in this database.")
        self.user = get_user_model().objects.create_user(
            username="slackrules", email="dev+slackrules@dtcdev.click"
        )
        EmailAddress.objects.create(
            user=self.user, email=self.user.email, verified=True, primary=True
        )
        self.client.force_login(self.user)

    def test_form_shows_three_required_boxes_linking_the_existing_docs(self):
        response = self.client.get(JOIN)
        for path in RULES_DOCUMENT_PATHS:
            self.assertContains(response, f'href="/docs/{path}"')
        for name in RULES_FIELD_NAMES:
            self.assertContains(response, f'name="{name}"')
        self.assertContains(response, "community guidelines")
        self.assertContains(response, "how to ask questions")
        self.assertContains(response, "rules for promoting my own content")

    def test_each_missing_box_blocks_the_request(self):
        for missing in RULES_FIELD_NAMES:
            data = {**PROFILE, **{k: v for k, v in RULES.items() if k != missing}}
            response = self.client.post(JOIN, data)
            self.assertEqual(response.status_code, 200)
            self.assertContains(response, "Confirm that you have read the")
        self.assertFalse(Application.objects.filter(user=self.user).exists())
        self.assertFalse(RulesAcknowledgement.objects.filter(user=self.user).exists())

    def test_all_three_boxes_store_the_acknowledgement_with_a_timestamp(self):
        response = self.client.post(JOIN, {**PROFILE, **RULES})
        self.assertEqual(response.status_code, 302)
        ack = RulesAcknowledgement.objects.get(user=self.user)
        self.assertIsNotNone(ack.acknowledged_at)
        self.assertEqual(ack.documents, list(RULES_DOCUMENT_PATHS))
        self.assertTrue(Application.objects.filter(user=self.user).exists())


class SlackRulesSignedOutPanelTests(TestCase):
    """The mandatory boxes live only behind sign-in: the signed-out panel
    offers the account ways in (returning to the join state) and no form."""

    def test_signed_out_panel_has_no_rules_boxes(self):
        response = self.client.get(JOIN)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Create a free account")
        for name in RULES_FIELD_NAMES:
            self.assertNotContains(response, f'name="{name}"')
