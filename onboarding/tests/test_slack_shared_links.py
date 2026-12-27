"""The vouch page's consent record: the community profile, shared per request.

Synthetic accounts only. The first consent is required to open the vouch
method's request and is recorded once, written only from the community
profile as it stands at that moment (there is no separate editor); an
unverified member's consent rides the emailed link and shares nothing until
it is clicked; a forged or legacy intent never gains consent; and a later
private edit waits for a new confirmation.
"""

from django.test import TestCase
from django.urls import reverse

from courses.models.learner_profile import LearnerProfile
from onboarding import services
from onboarding.models import PendingIntent
from slack_access.models import Application, LinkedInEvidence

from .test_slack_short_form import CONSENT, VOUCH, _confirm_last, _person

LINKEDIN = "https://www.linkedin.com/in/synthetic-public/"
GITHUB = "https://github.com/synthetic-public"
X = "https://x.com/synthetic_x"
WEBSITE = "https://synthetic.example"
BIO = "I want to discuss data pipelines"
RULES_ONLY = {k: v for k, v in CONSENT.items() if k != "public_profile_consent"}


def rows(application):
    return list(application.shared_links.values_list("kind", "url"))


class VouchConsentTests(TestCase):
    def test_consent_is_required_and_no_longer_asks_for_slack_or_posts(self):
        user = _person("consent", about_me=BIO, linkedin_url=LINKEDIN, github_url=GITHUB)
        self.client.force_login(user)
        page = self.client.get(VOUCH)
        form = page.context["form"]
        self.assertFalse(form["public_profile_consent"].value())
        self.assertEqual(list(form.fields)[-1], "public_profile_consent")
        self.assertContains(page, "so Slack members can recognize me")
        # The retired questions are gone, and the profile is not edited here.
        for name in ("slack_profile_url", "post_url", "share_linkedin", "about_me"):
            self.assertNotContains(page, f'name="{name}"')
        # Without the consent box the request is refused, pointing at the box.
        invalid = self.client.post(VOUCH, RULES_ONLY)
        self.assertEqual(invalid.status_code, 200)
        self.assertContains(invalid, 'href="#id_public_profile_consent"')
        self.assertContains(invalid, "Confirm that Slack members can see your community profile")
        self.assertNotContains(invalid, "recognize me.:")
        self.assertFalse(PendingIntent.objects.filter(user=user).exists())
        self.assertFalse(Application.objects.filter(user=user).exists())

    def test_the_first_consent_snapshots_the_community_profile(self):
        user = _person(
            "links-verified",
            about_me=BIO,
            linkedin_url=f"{LINKEDIN}?trk=x",
            x_url="@synthetic_x",
            personal_website_url="synthetic.example",
            github_url=GITHUB,
            company_name="Synthetic Corp",
        )
        self.client.force_login(user)
        response = self.client.post(VOUCH, CONSENT)
        self.assertEqual(response.status_code, 302)
        application = Application.objects.get(user=user)
        self.assertEqual(application.vouch_bio, BIO)
        self.assertEqual(application.vouch_display_name, user.get_full_name())
        self.assertIsNotNone(application.vouch_profile_consented_at)
        # The record carries the profile's shareable links, cleaned: the
        # tracking query dropped, the @handle and the bare domain expanded.
        self.assertEqual(
            rows(application),
            [("linkedin", LINKEDIN), ("github", GITHUB), ("x", X), ("website", WEBSITE)],
        )
        # The vouch route submits no LinkedIn evidence: the row every request
        # carries still awaits a post the member never sent.
        evidence = LinkedInEvidence.objects.get(application=application)
        self.assertEqual(evidence.status, LinkedInEvidence.Status.AWAITING)
        self.assertEqual((evidence.post_url, evidence.profile_url), ("", ""))
        # The profile itself is untouched: consent records, never rewrites.
        profile = LearnerProfile.objects.get(user=user)
        self.assertEqual(profile.linkedin_url, f"{LINKEDIN}?trk=x")
        self.assertEqual(profile.company_name, "Synthetic Corp")

    def test_a_later_edit_waits_for_a_new_confirmation(self):
        user = _person("reconsent", about_me=BIO, x_url="@synthetic_x")
        self.client.force_login(user)
        self.client.post(VOUCH, CONSENT)
        application = Application.objects.get(user=user)
        LearnerProfile.objects.filter(user=user).update(
            about_me="Changed bio", x_url="https://x.com/renamed"
        )
        # The record keeps what was approved; the ready page asks to share
        # again, and the only field it asks is the consent.
        page = self.client.get(VOUCH)
        self.assertEqual(page.context["state"], "ready")
        self.assertTrue(page.context["stale"])
        self.assertEqual(set(page.context["form"].fields), {"public_profile_consent"})
        self.assertContains(page, "changed since you approved")
        self.assertEqual(rows(application), [("x", X)])
        self.assertEqual(Application.objects.get(user=user).vouch_bio, BIO)
        # Sharing again re-snapshots the profile as it now stands.
        response = self.client.post(VOUCH, {"public_profile_consent": "on"})
        self.assertEqual(response.status_code, 302)
        application = Application.objects.get(user=user)
        self.assertEqual(application.vouch_bio, "Changed bio")
        self.assertEqual(rows(application), [("x", "https://x.com/renamed")])

    def test_unverified_request_does_not_share_until_email_confirmation(self):
        user = _person(
            "links-unverified",
            verified=False,
            about_me=BIO,
            linkedin_url=LINKEDIN,
            github_url=GITHUB,
        )
        self.client.force_login(user)
        response = self.client.post(
            VOUCH, {**CONSENT, "heard_from": "other", "heard_from_other": "A study group"}
        )
        intent = PendingIntent.objects.get(user=user)
        self.assertRedirects(
            response,
            reverse("onboarding:sent", args=[intent.public_id]),
            fetch_redirect_response=False,
        )
        self.assertFalse(Application.objects.filter(user=user).exists())
        self.assertIs(intent.answers["public_profile_consent"], True)
        # Nothing is shared yet, and the "check your email" page is private.
        self.assertNotContains(self.client.get(response["Location"]), GITHUB)
        self.client.post(_confirm_last())
        application = Application.objects.get(user=user)
        self.assertEqual(rows(application), [("linkedin", LINKEDIN), ("github", GITHUB)])
        self.assertEqual(application.vouch_bio, BIO)
        self.assertEqual(application.vouch_display_name, user.get_full_name())
        self.assertEqual(
            (application.heard_from, application.heard_from_other), ("other", "A study group")
        )

    def test_signed_out_or_legacy_intent_never_gains_consent(self):
        for label, signed_in in (("forged", False), ("legacy", True)):
            with self.subTest(label=label):
                user = _person(label, verified=False)
                answers: dict[str, object] = {
                    "display_name": "Synthetic Display Name",
                    "about_me": BIO,
                    "linkedin_url": LINKEDIN,
                    "vouch_links": {"linkedin": LINKEDIN},
                }
                if not signed_in:
                    answers["public_profile_consent"] = True
                intent = services.start_intent(
                    action="slack",
                    email=user.email,
                    user=user if signed_in else None,
                    answers=answers,
                ).intent
                services.complete_intent(intent, proven=True)
                application = Application.objects.get(user=user)
                self.assertEqual(rows(application), [])
                self.assertIsNone(application.vouch_profile_consented_at)
                self.assertEqual(application.vouch_bio, "")
                self.assertEqual(application.vouch_display_name, "")
