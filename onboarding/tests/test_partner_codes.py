"""Partner codes (W3 ``partners.services``) carried through onboarding: attribution only."""

from __future__ import annotations

from datetime import timedelta
from typing import Any
from urllib.parse import parse_qs, urlsplit

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.models import User
from onboarding.models import PendingIntent
from partners import services as partner_services
from partners.models import PartnerCode, PartnerRedemption
from slack_access.models import Application

from .test_engine import _address, _last_token, _member

VOUCH = "/community/slack/join/vouch/"
RULES = {"rules_guidelines": "on", "rules_asking": "on", "rules_promotion": "on"}
CONSENT = {"public_profile_consent": "on"}


def _code(**overrides) -> PartnerCode:
    values = {
        "partner_name": "Synthetic Partner",
        "code": "SYNTH-ONB",
        "destination": "/community/slack/",
        "expires_at": timezone.now() + timedelta(days=30),
    }
    values.update(overrides)
    return PartnerCode.objects.create(**values)


class PartnerCodeOnboardingTests(TestCase):
    def _signup(self, name: str, **data) -> None:
        # The vouch method's page (/community/slack/join/vouch/, #670), signed
        # in on an account whose address the emailed link still has to
        # confirm. The hidden partner input travels back with the form, the
        # way a browser posts it. The community profile has its bio: the vouch
        # page opens a request only for a complete profile (#670).
        self.client.force_login(_member(name, verified=False, bio=True))
        self.client.post(
            f"{VOUCH}?partner=SYNTH-ONB",
            {"partner": "SYNTH-ONB", **RULES, **CONSENT, **data},
        )

    def test_partner_link_carries_the_code_into_the_questionnaire(self):
        _code()
        redirect = self.client.get("/community/slack/?partner=SYNTH-ONB")
        self.assertEqual(urlsplit(redirect["Location"]).path, "/community/slack/join/")
        self.assertEqual(parse_qs(urlsplit(redirect["Location"]).query), {"partner": ["SYNTH-ONB"]})
        self.client.force_login(_member("viewer", bio=True))
        page = self.client.get(f"{VOUCH}?partner=SYNTH-ONB")
        self.assertContains(page, "Partner code: <strong>SYNTH-ONB</strong>", html=False)
        self.assertContains(page, 'name="partner" value="SYNTH-ONB"')

    def test_a_remembered_partner_link_prefills_the_code(self):
        code = _code()
        self.client.force_login(_member("remembered", bio=True))
        session = self.client.session
        session[partner_services.SESSION_KEY] = code.code
        session.save()
        page = self.client.get(VOUCH)
        self.assertContains(page, "Partner code: <strong>SYNTH-ONB</strong>", html=False)
        self.assertContains(page, 'name="partner" value="SYNTH-ONB"')

    def test_code_through_verification_and_completion_redeems_once(self):
        code = _code()
        self._signup("carried")
        intent = PendingIntent.objects.get()
        self.assertEqual(intent.context, {"partner_code": "SYNTH-ONB"})
        self.assertFalse(PartnerRedemption.objects.exists())
        url = reverse("onboarding:confirm", args=[_last_token()])
        self.client.post(url)
        self.client.post(url)
        user = User.objects.get(email=_address("carried"))
        redemption = PartnerRedemption.objects.get()
        self.assertEqual(redemption.user_id, user.pk)
        self.assertEqual(redemption.intent_ref, str(intent.public_id))
        code.refresh_from_db()
        self.assertEqual(code.redemption_count, 1)

    def test_a_code_never_changes_the_slack_request(self):
        _code()
        self._signup("state")
        self.client.post(reverse("onboarding:confirm", args=[_last_token()]))
        application = Application.objects.get(user__email=_address("state"))
        self.assertEqual(application.state, Application.State.PENDING)
        self.assertIsNone(application.sponsor_id)
        self.assertFalse(application.approval_source)

    def test_unusable_codes_are_ignored_and_signup_completes(self):
        cases: dict[str, dict[str, Any]] = {
            "expired": {"expires_at": timezone.now() - timedelta(days=1)},
            "disabled": {"is_disabled": True, "disabled_at": timezone.now()},
            "exhausted": {"max_redemptions": 1, "redemption_count": 1},
        }
        for name, overrides in cases.items():
            with self.subTest(name):
                PartnerCode.objects.all().delete()
                _code(**overrides)
                self.client.logout()
                self._signup(name)
                intent = PendingIntent.objects.get(email_normalized=_address(name))
                self.assertEqual(intent.context, {})
                self.client.post(reverse("onboarding:confirm", args=[_last_token()]))
                self.assertTrue(Application.objects.filter(user__email=_address(name)).exists())
        self.assertFalse(PartnerRedemption.objects.exists())

    def test_a_code_that_stops_being_usable_before_the_click_is_not_redeemed(self):
        code = _code()
        self._signup("late")
        code.is_disabled = True
        code.disabled_at = timezone.now()
        code.save(update_fields=["is_disabled", "disabled_at"])
        self.client.post(reverse("onboarding:confirm", args=[_last_token()]))
        self.assertTrue(Application.objects.filter(user__email=_address("late")).exists())
        self.assertFalse(PartnerRedemption.objects.exists())

    def test_a_company_domain_mismatch_drops_the_code(self):
        _code(email_domain="partner.example")
        self._signup("outsider")
        self.assertEqual(PendingIntent.objects.get().context, {})
        self.client.post(reverse("onboarding:confirm", args=[_last_token()]))
        self.assertTrue(Application.objects.filter(user__email=_address("outsider")).exists())
        self.assertFalse(PartnerRedemption.objects.exists())

    def test_a_verified_member_redeems_at_once(self):
        member = _member("member", bio=True)
        _code()
        self.client.force_login(member)
        self.client.post(VOUCH, {**RULES, **CONSENT, "partner": "SYNTH-ONB"})
        # A repeat submit never counts the code twice.
        self.client.post(VOUCH, {**RULES, **CONSENT, "partner": "SYNTH-ONB"})
        self.assertEqual(PartnerRedemption.objects.filter(user=member).count(), 1)
        self.assertEqual(PartnerCode.objects.get().redemption_count, 1)
