"""Profile consent through the live join form and email confirmation."""

from django.urls import reverse

from courses.models.learner_profile import LearnerProfile
from onboarding import services
from onboarding.models import PendingIntent
from slack_access.models import Application, LinkedInEvidence

from .test_slack_short_form import JOIN, _confirm_last, _LandingTestCase, _person

LINKEDIN = "https://www.linkedin.com/in/synthetic-public/"
GITHUB = "https://github.com/synthetic-public"
X = "https://x.com/synthetic_x"
BIO = "I want to discuss data pipelines"
NAME = "Synthetic Display Name"
CONSENT = {
    "public_profile_consent": "on",
    "rules_guidelines": "on",
    "rules_asking": "on",
    "rules_promotion": "on",
}


def rows(application):
    return list(application.shared_links.values_list("kind", "url"))


class PublicProfileJoinTests(_LandingTestCase):
    def join(self, user, **fields):
        self.client.force_login(user)
        return self.client.post(JOIN, {"about_me": BIO, **fields})

    def test_consent_is_required_and_no_longer_asks_for_slack_or_posts(self):
        user = _person("consent", linkedin_url=LINKEDIN, github_url=GITHUB)
        self.client.force_login(user)
        page = self.client.get(JOIN)
        form = page.context["join_panel"]["form"]
        self.assertFalse(form["public_profile_consent"].value())
        self.assertEqual(list(form.fields)[-1], "public_profile_consent")
        self.assertNotContains(page, 'name="slack_profile_url"')
        self.assertNotContains(page, 'name="post_url"')
        self.assertNotContains(page, 'name="share_linkedin"')
        invalid = self.join(user, linkedin_url=LINKEDIN)
        self.assertEqual(invalid.status_code, 200)
        self.assertContains(invalid, 'href="#id_public_profile_consent"')
        self.assertNotContains(invalid, "recognize me.:")
        self.assertFalse(PendingIntent.objects.filter(user=user).exists())
        self.assertFalse(Application.objects.filter(user=user).exists())

    def test_verified_request_snapshots_only_the_submitted_profile(self):
        user = _person("links-verified", linkedin_url=LINKEDIN)
        response = self.join(user, **CONSENT, github_url=GITHUB, x_url="@synthetic_x")
        self.assertRedirects(response, "/community/slack/", fetch_redirect_response=False)
        application = Application.objects.get(user=user)
        self.assertEqual(application.vouch_bio, BIO)
        self.assertIsNotNone(application.vouch_profile_consented_at)
        self.assertEqual(rows(application), [("github", GITHUB), ("x", X)])
        profile = LearnerProfile.objects.get(user=user)
        self.assertEqual(profile.github_url, GITHUB)
        self.assertEqual(profile.linkedin_url, LINKEDIN)
        self.assertEqual(LinkedInEvidence.objects.get(application=application).post_url, "")

    def test_unverified_request_does_not_share_until_email_confirmation(self):
        user = _person("links-unverified", verified=False)
        response = self.join(
            user, **CONSENT, display_name=NAME, linkedin_url=LINKEDIN, github_url=GITHUB
        )
        intent = PendingIntent.objects.get(user=user)
        self.assertRedirects(
            response,
            reverse("onboarding:sent", args=[intent.public_id]),
            fetch_redirect_response=False,
        )
        self.assertFalse(Application.objects.filter(user=user).exists())
        self.assertIs(intent.answers["public_profile_consent"], True)
        self.assertNotContains(self.client.get(response["Location"]), GITHUB)
        self.client.post(_confirm_last())
        application = Application.objects.get(user=user)
        self.assertEqual(rows(application), [("linkedin", LINKEDIN), ("github", GITHUB)])
        self.assertEqual(application.vouch_bio, BIO)
        self.assertEqual(application.vouch_display_name, NAME)

    def test_signed_out_or_legacy_intent_never_gains_consent(self):
        for label, signed_in in (("forged", False), ("legacy", True)):
            with self.subTest(label=label):
                user = _person(label, verified=False)
                answers: dict[str, object] = {
                    "display_name": NAME,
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
