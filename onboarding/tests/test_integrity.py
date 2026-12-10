"""A signed-out start for someone else's address cannot rewrite their answers (#670 review)."""

from __future__ import annotations

from community_base.mail.models import EmailDelivery
from django.test import TestCase
from django.urls import reverse

from onboarding import services
from onboarding.models import EntranceAnswers, PendingIntent
from slack_access.models import Application

from .test_engine import ANSWERS, _address, _last_token, _member

ATTACKER = {"who": "Attacker", "what": "Attacker text", "work": "Evil Corp"}


class AnswerIntegrityTests(TestCase):
    def _attack(self, name: str) -> str:
        self.client.post("/onboarding/slack/", {**ATTACKER, "email": _address(name)})
        self.client.logout()
        return _last_token()

    def test_existing_answers_survive_a_confirmed_signed_out_start(self):
        victim = _member("victim", answers=True)
        token = self._attack("victim")
        page = self.client.get(reverse("onboarding:confirm", args=[token]))
        self.assertContains(page, "Evil Corp")
        self.assertContains(page, "This wasn't me")
        self.client.post(reverse("onboarding:confirm", args=[token]))
        answers = EntranceAnswers.objects.get(user=victim)
        self.assertEqual(answers.who, "A returning member")
        self.assertEqual(Application.objects.get(user=victim).who, "A returning member")

    def test_an_account_without_answers_takes_the_confirmed_ones(self):
        member = _member("blank")
        token = self._attack("blank")
        self.client.post(reverse("onboarding:confirm", args=[token]))
        self.assertEqual(EntranceAnswers.objects.get(user=member).who, "Attacker")

    def test_signed_in_member_still_updates_their_own_answers(self):
        member = _member("own", verified=False, answers=True)
        self.client.force_login(member)
        self.client.post("/onboarding/slack/", ANSWERS)
        self.client.post(reverse("onboarding:confirm", args=[_last_token()]))
        self.assertEqual(EntranceAnswers.objects.get(user=member).who, ANSWERS["who"])

    def test_declining_discards_the_request_and_creates_nothing(self):
        token = self._attack("decliner")
        url = reverse("onboarding:confirm", args=[token])
        response = self.client.post(url, {"action": "decline"})
        self.assertContains(response, "Request discarded")
        self.assertFalse(PendingIntent.objects.exists())
        self.assertFalse(Application.objects.exists())
        self.assertFalse(EntranceAnswers.objects.exists())
        self.assertFalse(EmailDelivery.objects.filter(purpose=services.FOLLOWUP_PURPOSE).exists())
        self.assertEqual(self.client.post(url).status_code, 404)
