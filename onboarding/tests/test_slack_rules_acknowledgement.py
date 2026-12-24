"""The Slack join method pages' rules acknowledgement and the retired form (#670).

The three mandatory community-rules boxes live on the vouch and LinkedIn
method pages; each missing box blocks the request, and the acknowledgement is
stored with its timestamp once the request is accepted.  The retired Join
Slack panel on ``/slack?join=1`` is a redirect: no boxes, no panel.
"""

from allauth.account.models import EmailAddress
from django.contrib.auth import get_user_model
from django.test import TestCase

from slack_access.forms import RULES_DOCUMENT_PATHS, RULES_FIELD_NAMES
from slack_access.models import Application, RulesAcknowledgement

VOUCH_PAGE = "/community/slack/join/vouch"
CHOOSER = "/community/slack/join"
BIO = "Synthetic bio"
CONSENT = {"public_profile_consent": "on"}
RULES = dict.fromkeys(RULES_FIELD_NAMES, "on")


class SlackRulesAcknowledgementTests(TestCase):
    def setUp(self):
        user = get_user_model().objects.create_user(
            username="slackrules", email="dev+slackrules@dtcdev.click"
        )
        EmailAddress.objects.create(user=user, email=user.email, verified=True, primary=True)
        from courses.models.learner_profile import LearnerProfile

        LearnerProfile.objects.create(user=user, about_me=BIO)
        self.user = user
        self.client.force_login(user)

    def test_form_shows_three_required_boxes_linking_the_existing_docs(self):
        response = self.client.get(VOUCH_PAGE)
        for path in RULES_DOCUMENT_PATHS:
            self.assertContains(response, f'href="/docs/{path.rstrip("/")}"')
        for name in RULES_FIELD_NAMES:
            self.assertContains(response, f'name="{name}"')
        self.assertContains(response, "community guidelines")
        self.assertContains(response, "how to ask questions")
        self.assertContains(response, "rules for promoting my own content")

    def test_each_missing_box_blocks_the_request(self):
        for missing in RULES_FIELD_NAMES:
            data = {**CONSENT, **{k: v for k, v in RULES.items() if k != missing}}
            response = self.client.post(VOUCH_PAGE, data)
            self.assertEqual(response.status_code, 200)
            self.assertContains(response, "Confirm that you have read the")
        self.assertFalse(Application.objects.filter(user=self.user).exists())
        self.assertFalse(RulesAcknowledgement.objects.filter(user=self.user).exists())

    def test_all_three_boxes_store_the_acknowledgement_with_a_timestamp(self):
        response = self.client.post(VOUCH_PAGE, {**CONSENT, **RULES})
        self.assertEqual(response.status_code, 302)
        ack = RulesAcknowledgement.objects.get(user=self.user)
        self.assertIsNotNone(ack.acknowledged_at)
        self.assertEqual(ack.documents, list(RULES_DOCUMENT_PATHS))
        self.assertTrue(Application.objects.filter(user=self.user).exists())


class SlackRulesSignedOutTests(TestCase):
    """The mandatory boxes live only behind sign-in: the chooser offers the
    methods and no form."""

    def test_signed_out_chooser_has_no_rules_boxes(self):
        response = self.client.get(CHOOSER)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Ask a member to vouch")
        for name in RULES_FIELD_NAMES:
            self.assertNotContains(response, f'name="{name}"')
