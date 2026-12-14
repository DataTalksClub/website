"""Partner codes (W3 ``partners.services``) carried through onboarding: attribution only."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.models import User
from onboarding.models import PendingIntent
from partners import services as partner_services
from partners.models import PartnerCode, PartnerRedemption
from slack_access.models import Application

from .test_engine import PROFILE, _address, _last_token, _member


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
    def _signup(self, name: str, query: str = "&partner=SYNTH-ONB", **data) -> None:
        # The Join Slack form on /slack (AC revisions 4-5), signed in on an
        # account whose address the emailed link still has to confirm.
        self.client.force_login(_member(name, verified=False))
        self.client.post(
            f"/slack?join=1{query}",
            {
                **PROFILE,
                "partner": "SYNTH-ONB",
                "public_profile_consent": "on",
                "rules_guidelines": "on",
                "rules_asking": "on",
                "rules_promotion": "on",
                **data,
            },
        )

    def test_partner_link_carries_the_code_into_the_questionnaire(self):
        _code()
        redirect = self.client.get("/community/slack/?partner=SYNTH-ONB")
        self.assertEqual(redirect["Location"], "/slack?join=1&partner=SYNTH-ONB#join")
        self.client.force_login(_member("viewer"))
        page = self.client.get("/slack?join=1&partner=SYNTH-ONB")
        self.assertContains(page, "Partner code: <strong>SYNTH-ONB</strong>", html=False)
        self.assertContains(page, 'name="partner" value="SYNTH-ONB"')

    def test_a_remembered_partner_link_prefills_the_code(self):
        code = _code()
        self.client.force_login(_member("remembered"))
        session = self.client.session
        session[partner_services.SESSION_KEY] = code.code
        session.save()
        page = self.client.get("/slack?join=1")
        self.assertContains(page, "Partner code: <strong>SYNTH-ONB</strong>", html=False)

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
        self.client.post(
            "/slack?join=1&partner=SYNTH-ONB",
            {
                "partner": "SYNTH-ONB",
                "public_profile_consent": "on",
                "rules_guidelines": "on",
                "rules_asking": "on",
                "rules_promotion": "on",
                **PROFILE,
            },
        )
        self.client.post(
            "/slack?join=1&partner=SYNTH-ONB",
            {
                "partner": "SYNTH-ONB",
                "public_profile_consent": "on",
                "rules_guidelines": "on",
                "rules_asking": "on",
                "rules_promotion": "on",
                **PROFILE,
            },
        )
        self.assertEqual(PartnerRedemption.objects.filter(user=member).count(), 1)
        self.assertEqual(PartnerCode.objects.get().redemption_count, 1)
