"""The Slack request as a profile-completion step on /slack (intake 2955fb98).

Synthetic accounts only. Covers prefill, save and readback on the same
``LearnerProfile`` Account settings edits, the email-verification gate,
fill-only for an intent started without an account, URL validation, privacy
of the request's review data, and that generic onboarding is unchanged.
"""

import re

from allauth.account.models import EmailAddress
from community_base.mail.models import EmailDelivery
from django.contrib.auth import get_user_model
from django.test import Client, TestCase
from django.urls import reverse

from courses.models.learner_profile import LearnerProfile
from onboarding import services
from onboarding.models import PendingIntent
from slack_access.models import Application, LinkedInEvidence

User = get_user_model()
JOIN = "/slack?join=1"
CONSENT = {
    "public_profile_consent": "on",
    "rules_guidelines": "on",
    "rules_asking": "on",
    "rules_promotion": "on",
}
CONFIRM_LINK = re.compile(r"/onboarding/confirm/([^/]+)/")


def _address(name):
    return f"dev+slackprofile-{name}@dtcdev.click"


def _person(name, *, verified=True, **profile):
    user = User.objects.create_user(
        username=f"slackprofile-{name}",
        email=_address(name),
        first_name="Synthetic",
        last_name=name.title(),
    )
    EmailAddress.objects.create(user=user, email=user.email, verified=verified, primary=True)
    if profile:
        LearnerProfile.objects.update_or_create(user=user, defaults=profile)
    return user


def _confirm_last():
    delivery = EmailDelivery.objects.filter(purpose=services.VERIFY_PURPOSE).latest("pk")
    match = CONFIRM_LINK.search(delivery.context_data["confirm_url"])
    assert match is not None
    return reverse("onboarding:confirm", args=[match.group(1)])


class _LandingTestCase(TestCase):
    def setUp(self):
        if self.client.get("/slack").status_code == 404:
            self.skipTest("The Slack landing record is not seeded in this database.")


class SlackProfileStepPageTests(_LandingTestCase):
    def test_signed_in_member_sees_the_profile_step_not_the_entrance_questions(self):
        self.client.force_login(_person("page"))
        response = self.client.get(JOIN)
        self.assertContains(response, "Complete your profile")
        for label in (
            "Short bio",
            "LinkedIn profile URL",
            "GitHub profile URL",
            "X profile",
            "Personal website",
        ):
            self.assertContains(response, label)
        for question in ("Who are you?", "What do you do?", "Where do you work or study?"):
            self.assertNotContains(response, question)
        self.assertNotContains(response, 'name="email"')
        self.assertContains(response, "will be public on my vouch page")

    def test_saved_profile_is_prefilled(self):
        user = _person(
            "prefill",
            about_me="I build synthetic pipelines",
            linkedin_url="https://www.linkedin.com/in/synthetic-prefill/",
            x_url="https://x.com/synthetic_pf",
            personal_website_url="https://synthetic.example/",
        )
        self.client.force_login(user)
        response = self.client.get(JOIN)
        self.assertContains(response, "I build synthetic pipelines")
        self.assertContains(response, 'value="https://www.linkedin.com/in/synthetic-prefill/"')
        self.assertContains(response, 'value="https://x.com/synthetic_pf"')
        self.assertContains(response, 'value="https://synthetic.example/"')

    def test_generic_onboarding_asks_the_same_profile_step(self):
        # The questionnaire is the profile step for every signup (intake 2955fb98).
        response = self.client.get("/onboarding/newsletter/")
        self.assertContains(response, "Short bio")
        for name in ("about_me", "linkedin_url", "x_url", "personal_website_url"):
            self.assertContains(response, f'name="{name}"')
        self.assertNotContains(response, "Who are you?")
        for name in ("who", "work", "what", "not_working"):
            self.assertNotContains(response, f'name="{name}"')


class SlackProfileSubmitTests(_LandingTestCase):
    def test_verified_member_submit_opens_request_and_saves_profile(self):
        user = _person(
            "submit",
            company_name="Synthetic Corp",
            github_url="https://github.com/synthetic-keep",
        )
        self.client.force_login(user)
        response = self.client.post(
            JOIN,
            {
                **CONSENT,
                "about_me": "I want to discuss data pipelines",
                "linkedin_url": "https://www.linkedin.com/in/synthetic-submit/?trk=x",
                "x_url": "https://twitter.com/synthetic_sub",
                "personal_website_url": "synthetic.example",
            },
        )
        self.assertRedirects(response, "/community/slack/", fetch_redirect_response=False)
        self.assertIn("no-store", response["Cache-Control"])
        application = Application.objects.get(user=user)
        self.assertEqual(application.state, Application.State.PENDING)
        profile = LearnerProfile.objects.get(user=user)
        self.assertEqual(profile.about_me, "I want to discuss data pipelines")
        self.assertEqual(profile.linkedin_url, "https://www.linkedin.com/in/synthetic-submit/")
        self.assertEqual(profile.x_url, "https://x.com/synthetic_sub")
        self.assertEqual(profile.personal_website_url, "https://synthetic.example")
        self.assertEqual(profile.github_url, "https://github.com/synthetic-keep")
        # Settings read the same values back.
        settings_page = self.client.get(reverse("account_settings"))
        self.assertContains(settings_page, 'value="https://x.com/synthetic_sub"')
        self.assertContains(settings_page, "I want to discuss data pipelines")
        # The request's review data never lands on the profile.
        evidence = LinkedInEvidence.objects.get(application=application)
        for value in (profile.about_me, profile.linkedin_url, profile.x_url):
            self.assertNotIn(evidence.code, value or "")
        # The join section now shows the request, not a second form.
        self.assertContains(self.client.get(JOIN), 'data-slack-join="application"')

    def test_bio_is_required_and_links_are_validated_on_slack(self):
        user = _person("invalid")
        self.client.force_login(user)
        response = self.client.post(
            JOIN,
            {
                **CONSENT,
                "about_me": "  ",
                "linkedin_url": "https://example.com/in/x",
                "x_url": "https://x.com/home",
                "personal_website_url": "not a url",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn("no-store", response["Cache-Control"])
        self.assertContains(response, 'data-slack-join="form"')
        self.assertContains(response, "a11y-error-summary")
        self.assertContains(response, "Enter a valid LinkedIn profile URL")
        self.assertContains(response, "Enter a valid X profile URL")
        self.assertContains(response, "Enter a valid personal website URL")
        self.assertFalse(Application.objects.exists())
        self.assertFalse(PendingIntent.objects.exists())

    def test_post_without_csrf_is_refused(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(_person("csrf"))
        response = client.post(JOIN, {"about_me": "Bio"})
        self.assertEqual(response.status_code, 403)
        self.assertFalse(PendingIntent.objects.exists())

    def test_signed_out_post_goes_to_sign_in_and_writes_nothing(self):
        response = self.client.post(JOIN, {"about_me": "Bio"})
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response["Location"].startswith("/accounts/login/?next="))
        self.assertFalse(PendingIntent.objects.exists())

    def test_an_existing_legacy_link_cannot_be_published_but_can_be_omitted(self):
        legacy = "http://linkedin.com/pub/legacy-synthetic"
        user = _person("legacy", linkedin_url=legacy)
        self.client.force_login(user)
        invalid = self.client.post(JOIN, {**CONSENT, "about_me": "Bio", "linkedin_url": legacy})
        self.assertContains(invalid, "Enter a valid LinkedIn profile URL")
        response = self.client.post(JOIN, {**CONSENT, "about_me": "Bio"})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(LearnerProfile.objects.get(user=user).linkedin_url, legacy)

    def test_omitted_fields_keep_their_stored_values(self):
        user = _person(
            "omitted",
            x_url="https://x.com/keep_me",
            personal_website_url="https://keep.example/",
        )
        self.client.force_login(user)
        self.client.post(JOIN, {**CONSENT, "about_me": "Only the bio"})
        profile = LearnerProfile.objects.get(user=user)
        self.assertEqual(profile.about_me, "Only the bio")
        self.assertEqual(profile.x_url, "https://x.com/keep_me")
        self.assertEqual(profile.personal_website_url, "https://keep.example/")

    def test_unverified_member_saves_nothing_until_confirmed(self):
        user = _person("unverified", verified=False)
        self.client.force_login(user)
        page = self.client.get(JOIN)
        self.assertContains(page, "to confirm your address")
        response = self.client.post(
            JOIN, {**CONSENT, "about_me": "Pending bio", "x_url": "https://x.com/pending"}
        )
        intent = PendingIntent.objects.get(user=user)
        self.assertRedirects(
            response,
            reverse("onboarding:sent", args=[intent.public_id]),
            fetch_redirect_response=False,
        )
        self.assertFalse(Application.objects.exists())
        self.assertFalse(LearnerProfile.objects.filter(user=user, x_url__gt="").exists())
        self.assertEqual(intent.answers["about_me"], "Pending bio")
        sent = self.client.get(response["Location"])
        self.assertContains(sent, 'href="/slack?join=1#join"')
        confirm = self.client.get(_confirm_last())
        self.assertContains(confirm, "Pending bio")
        self.client.post(_confirm_last())
        self.assertEqual(LearnerProfile.objects.get(user=user).x_url, "https://x.com/pending")
        self.assertTrue(Application.objects.filter(user=user).exists())

    def test_intent_without_a_signed_in_starter_only_fills_gaps(self):
        user = _person("victim", about_me="Owner's bio", linkedin_url="")
        intent = services.start_intent(
            action="slack",
            email=user.email,
            answers={
                "about_me": "Typed by someone else",
                "linkedin_url": "https://www.linkedin.com/in/someone-else/",
                "x_url": "https://x.com/someone_else",
            },
        ).intent
        services.complete_intent(intent, proven=True)
        profile = LearnerProfile.objects.get(user=user)
        self.assertEqual(profile.about_me, "Owner's bio")
        self.assertEqual(profile.linkedin_url, "https://www.linkedin.com/in/someone-else/")
        self.assertEqual(profile.x_url, "https://x.com/someone_else")

    def test_existing_applicant_keeps_their_request(self):
        user = _person("existing")
        self.client.force_login(user)
        self.client.post(JOIN, {**CONSENT, "about_me": "First bio"})
        application = Application.objects.get(user=user)
        response = self.client.post(JOIN, {"about_me": "Second bio"})
        self.assertEqual(response["Location"], "/slack?join=1#join")
        application.refresh_from_db()
        self.assertEqual(application.state, Application.State.PENDING)
        self.assertEqual(LearnerProfile.objects.get(user=user).about_me, "First bio")
        self.assertEqual(Application.objects.filter(user=user).count(), 1)


class AccountSettingsXFieldTests(TestCase):
    def setUp(self):
        self.user = _person("settings")
        self.client.force_login(self.user)
        self.base = {
            "certificate_name": "",
            "github_url": "",
            "linkedin_url": "",
            "personal_website_url": "",
            "about_me": "",
        }

    def test_x_url_saves_and_reads_back(self):
        response = self.client.post(
            reverse("account_settings"), {**self.base, "x_url": "https://x.com/@synthetic_set"}
        )
        self.assertRedirects(response, reverse("account_settings"))
        self.assertEqual(
            LearnerProfile.objects.get(user=self.user).x_url, "https://x.com/synthetic_set"
        )
        page = self.client.get(reverse("account_settings"))
        self.assertContains(page, "X profile URL")
        self.assertContains(page, 'value="https://x.com/synthetic_set"')

    def test_invalid_x_url_is_refused(self):
        response = self.client.post(
            reverse("account_settings"), {**self.base, "x_url": "https://example.com/u"}
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Enter a valid X profile URL")

    def test_settings_post_without_the_field_keeps_x(self):
        LearnerProfile.objects.update_or_create(
            user=self.user, defaults={"x_url": "https://x.com/kept"}
        )
        self.client.post(reverse("account_settings"), self.base)
        self.assertEqual(LearnerProfile.objects.get(user=self.user).x_url, "https://x.com/kept")
