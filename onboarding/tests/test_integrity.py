"""A signed-out start for someone else's address cannot rewrite their profile (#670 review).

The Slack step completes the account's DataTalks.Club profile (intake
2955fb98): a confirmed signed-out start only fills profile fields the account
leaves empty, never replaces one, and never touches the entrance answers.
"""

from __future__ import annotations

from community_base.mail.models import EmailDelivery
from django.test import TestCase
from django.urls import reverse

from courses.models.learner_profile import LearnerProfile
from onboarding import services
from onboarding.models import EntranceAnswers, PendingIntent
from slack_access.models import Application

from .test_engine import SLACK_PROFILE, _address, _last_token, _member

ATTACKER = {
    "about_me": "Attacker text",
    "linkedin_url": "https://www.linkedin.com/in/attacker/",
    "x_url": "https://x.com/attacker",
}


class AnswerIntegrityTests(TestCase):
    def _attack(self, name: str) -> str:
        # There is no signed-out Slack form any more (AC revisions 4-5); the
        # engine still accepts a signed-out start, so the handler's
        # fill-only rule is exercised at that boundary.
        services.start_intent(action="slack", email=_address(name), answers=dict(ATTACKER))
        return _last_token()

    def test_a_signed_out_post_to_the_join_form_writes_nothing(self):
        victim = _member("nobody", answers=True)
        response = self.client.post("/slack?join=1", {**ATTACKER, "email": victim.email})
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response["Location"].startswith("/accounts/login/"))
        self.assertFalse(PendingIntent.objects.exists())
        self.assertFalse(LearnerProfile.objects.exists())

    def test_existing_profile_survives_a_confirmed_signed_out_start(self):
        victim = _member("victim", answers=True)
        LearnerProfile.objects.create(
            user=victim,
            about_me="Victim bio",
            linkedin_url="https://www.linkedin.com/in/victim/",
        )
        token = self._attack("victim")
        page = self.client.get(reverse("onboarding:confirm", args=[token]))
        self.assertContains(page, "This wasn't me")
        self.client.post(reverse("onboarding:confirm", args=[token]))
        profile = LearnerProfile.objects.get(user=victim)
        self.assertEqual(profile.about_me, "Victim bio")
        self.assertEqual(profile.linkedin_url, "https://www.linkedin.com/in/victim/")
        # Only an empty field is filled.
        self.assertEqual(profile.x_url, "https://x.com/attacker")
        self.assertEqual(EntranceAnswers.objects.get(user=victim).who, "A returning member")
        self.assertEqual(Application.objects.get(user=victim).who, "A returning member")

    def test_an_account_without_a_profile_takes_the_confirmed_one(self):
        member = _member("blank")
        token = self._attack("blank")
        self.client.post(reverse("onboarding:confirm", args=[token]))
        self.assertEqual(LearnerProfile.objects.get(user=member).about_me, "Attacker text")
        self.assertFalse(EntranceAnswers.objects.filter(user=member).exists())

    def test_signed_in_member_still_updates_their_own_profile(self):
        member = _member("own", verified=False, answers=True)
        LearnerProfile.objects.create(user=member, about_me="Old bio")
        self.client.force_login(member)
        self.client.post("/slack?join=1", SLACK_PROFILE)
        self.client.post(reverse("onboarding:confirm", args=[_last_token()]))
        self.assertEqual(
            LearnerProfile.objects.get(user=member).about_me, SLACK_PROFILE["about_me"]
        )

    def test_declining_discards_the_request_and_creates_nothing(self):
        token = self._attack("decliner")
        url = reverse("onboarding:confirm", args=[token])
        response = self.client.post(url, {"action": "decline"})
        self.assertContains(response, "Request discarded")
        self.assertFalse(PendingIntent.objects.exists())
        self.assertFalse(Application.objects.exists())
        self.assertFalse(EntranceAnswers.objects.exists())
        self.assertFalse(LearnerProfile.objects.exists())
        self.assertFalse(EmailDelivery.objects.filter(purpose=services.FOLLOWUP_PURPOSE).exists())
        self.assertEqual(self.client.post(url).status_code, 404)
