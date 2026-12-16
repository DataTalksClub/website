"""The Slack request's profile step is the community profile (#670).

Synthetic accounts only. The join pages never ask for or write profile
fields: the vouch method (/community/slack/join/vouch/) sends a member whose
community profile has no bio to the profile editor every member edits ("One
more step") and a member with a bio straight to its one consent form. Covers
the editor round trip (prefill, save, readback parity with Account settings),
the email-verification gate, fill-only for an intent started without an
account, the retired inline form's protections (CSRF, sign-in, stray profile
answers), and that generic onboarding is unchanged.
"""

import re
from urllib.parse import parse_qs, urlsplit

from allauth.account.models import EmailAddress
from community_base.mail.models import EmailDelivery
from django.contrib.auth import get_user_model
from django.test import Client, TestCase
from django.urls import reverse

from courses.models.learner_profile import LearnerProfile
from onboarding import services
from onboarding.models import PendingIntent
from slack_access.models import Application

User = get_user_model()
VOUCH = "/community/slack/join/vouch/"
EDITOR = "/accounts/welcome/"
VOUCH_RETURN = f"{VOUCH}#vouch-link"
CONSENT = {
    "public_profile_consent": "on",
    "rules_guidelines": "on",
    "rules_asking": "on",
    "rules_promotion": "on",
}
CONFIRM_LINK = re.compile(r"/onboarding/confirm/([^/]+)/")
#: The community profile editor's own fields (the registration card's). The
#: Slack step adds nothing to it: the bio and the links are the same fields.
WELCOME_BASE = {
    "certificate_name": "Synthetic",
    "country": "Germany",
    "registration_role": "data_analyst",
    "company_name": "",
    "years_experience": "",
    "github_url": "",
    "linkedin_url": "",
    "personal_website_url": "",
    "about_me": "",
}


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


class VouchProfileStepTests(TestCase):
    def test_a_member_with_a_bio_goes_straight_to_the_consent_form(self):
        self.client.force_login(_person("bypass", about_me="Ready bio"))
        page = self.client.get(VOUCH)
        self.assertEqual(page.context["state"], "form")
        self.assertContains(page, "Get my vouch link")
        self.assertNotContains(page, "One more step")
        # No profile editor here, no email field and none of the retired
        # entrance questions: the profile is completed where every member
        # edits it.
        for name in (
            "about_me",
            "linkedin_url",
            "github_url",
            "x_url",
            "personal_website_url",
            "email",
        ):
            self.assertNotContains(page, f'name="{name}"')
        for question in ("Who are you?", "What do you do?", "Where do you work or study?"):
            self.assertNotContains(page, question)

    def test_a_member_without_a_bio_sees_one_more_step_to_the_community_editor(self):
        user = _person("step")
        self.client.force_login(user)
        page = self.client.get(VOUCH)
        self.assertEqual(page.context["state"], "step")
        self.assertContains(page, "One more step")
        self.assertContains(page, "Complete community profile")
        self.assertNotContains(page, "<form")
        self.assertNotContains(page, 'name="public_profile_consent"')
        self.assertEqual(page.context["vouch_url"], "")
        # The one action opens the community profile editor and returns here.
        editor = urlsplit(page.context["profile_form_url"])
        self.assertEqual(editor.path, EDITOR)
        self.assertEqual(parse_qs(editor.query), {"next": [VOUCH_RETURN]})

    def test_the_editor_prefills_the_saved_profile_and_returns_to_the_vouch_link(self):
        user = _person(
            "roundtrip",
            about_me="I build synthetic pipelines",
            linkedin_url="https://www.linkedin.com/in/synthetic-roundtrip/",
            x_url="https://x.com/synthetic_rt",
            personal_website_url="https://synthetic.example/",
        )
        self.client.force_login(user)
        page = self.client.get(EDITOR, {"next": VOUCH_RETURN})
        # The editor's lede promises the return; whitespace-tolerant because
        # the template wraps the sentence across a source line.
        lede = " ".join(page.content.decode().split())
        self.assertIn("You come back to your vouch link after you save.", lede)
        # The saved profile prefills the editor, bio first and focused.
        self.assertIn("autofocus", page.context["form"].fields["about_me"].widget.attrs)
        self.assertContains(page, "I build synthetic pipelines")
        self.assertContains(page, 'value="https://www.linkedin.com/in/synthetic-roundtrip/"')
        self.assertContains(page, 'value="https://synthetic.example/"')
        for question in ("Who are you?", "What do you do?", "Where do you work or study?"):
            self.assertNotContains(page, question)
        # Saving returns to the vouch page. The editor writes its own fields;
        # a field it does not own (the X handle, an Account settings field)
        # is left alone.
        response = self.client.post(
            EDITOR,
            {
                **WELCOME_BASE,
                "linkedin_url": "https://www.linkedin.com/in/synthetic-roundtrip/",
                "personal_website_url": "https://synthetic.example/",
                "about_me": "I want to discuss data pipelines",
                "next": VOUCH_RETURN,
            },
        )
        self.assertRedirects(response, VOUCH_RETURN, fetch_redirect_response=False)
        profile = LearnerProfile.objects.get(user=user)
        self.assertEqual(profile.about_me, "I want to discuss data pipelines")
        self.assertEqual(profile.x_url, "https://x.com/synthetic_rt")
        # Account settings reads the same values back.
        settings_page = self.client.get(reverse("account_settings"))
        self.assertContains(settings_page, "I want to discuss data pipelines")
        self.assertContains(settings_page, 'value="https://x.com/synthetic_rt"')
        # The profile step is done: the vouch page now asks only its consent,
        # and the request's record carries the profile the member just saved.
        page = self.client.get(VOUCH)
        self.assertEqual(page.context["state"], "form")
        self.assertNotContains(page, "One more step")
        response = self.client.post(VOUCH, CONSENT)
        self.assertEqual(response.status_code, 302)
        application = Application.objects.get(user=user)
        self.assertEqual(application.state, Application.State.PENDING)
        self.assertEqual(application.vouch_bio, "I want to discuss data pipelines")
        page = self.client.get(VOUCH)
        self.assertEqual(page.context["state"], "ready")
        self.assertContains(page, "data-vouch-copy")
        self.assertContains(page, f"/community/slack/vouch/{application.vouch_key}/")

    def test_generic_onboarding_asks_the_same_profile_step(self):
        # The questionnaire is the profile step for every signup (intake 2955fb98).
        response = self.client.get("/onboarding/newsletter/")
        self.assertContains(response, "Short bio")
        for name in ("about_me", "linkedin_url", "x_url", "personal_website_url"):
            self.assertContains(response, f'name="{name}"')
        self.assertNotContains(response, "Who are you?")
        for name in ("who", "work", "what", "not_working"):
            self.assertNotContains(response, f'name="{name}"')


class VouchSubmitTests(TestCase):
    def test_a_stray_profile_post_is_never_validated_or_saved_here(self):
        user = _person("stray", about_me="Own bio", linkedin_url="https://www.linkedin.com/in/own/")
        self.client.force_login(user)
        stray = {
            "about_me": "Typed into the wrong form",
            "linkedin_url": "https://example.com/in/x",
            "x_url": "https://x.com/home",
            "personal_website_url": "not a url",
        }
        # Without the rules and the consent nothing is written or validated.
        response = self.client.post(VOUCH, stray)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "a11y-error-summary")
        self.assertFalse(Application.objects.exists())
        self.assertFalse(PendingIntent.objects.exists())
        # The stray answers are not asked, not validated, not saved: the
        # request opens all the same and the profile keeps its own values.
        response = self.client.post(VOUCH, {**CONSENT, **stray})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], VOUCH)
        self.assertIn("no-store", response["Cache-Control"])
        application = Application.objects.get(user=user)
        self.assertEqual(application.state, Application.State.PENDING)
        profile = LearnerProfile.objects.get(user=user)
        self.assertEqual(
            (profile.about_me, profile.linkedin_url),
            ("Own bio", "https://www.linkedin.com/in/own/"),
        )
        self.assertEqual(application.vouch_bio, "Own bio")

    def test_post_without_csrf_is_refused(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(_person("csrf", about_me="Bio"))
        response = client.post(VOUCH, CONSENT)
        self.assertEqual(response.status_code, 403)
        self.assertFalse(PendingIntent.objects.exists())

    def test_signed_out_post_goes_to_sign_in_and_writes_nothing(self):
        response = self.client.post(VOUCH, {"about_me": "Bio"})
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response["Location"].startswith("/accounts/login/?next="))
        self.assertFalse(PendingIntent.objects.exists())

    def test_a_stored_link_that_fails_validation_never_reaches_the_vouch_page(self):
        legacy = "http://linkedin.com/pub/legacy-synthetic"
        user = _person(
            "legacy",
            about_me="Bio",
            linkedin_url=legacy,
            github_url="https://github.com/synthetic-legacy",
        )
        self.client.force_login(user)
        response = self.client.post(VOUCH, CONSENT)
        self.assertEqual(response.status_code, 302)
        application = Application.objects.get(user=user)
        # The unshareable link is left out of the consent record; the valid
        # one travels.
        self.assertEqual(
            list(application.shared_links.values_list("kind", "url")),
            [("github", "https://github.com/synthetic-legacy")],
        )
        # The profile keeps the stored link (still editable in Account
        # settings) and an invalid one never blocks the request.
        self.assertEqual(LearnerProfile.objects.get(user=user).linkedin_url, legacy)

    def test_an_existing_request_is_never_reopened_by_a_repeat_post(self):
        user = _person("repeat", about_me="First bio")
        self.client.force_login(user)
        self.client.post(VOUCH, CONSENT)
        application = Application.objects.get(user=user)
        # A repeat post (the rules are not asked again) re-confirms the same
        # request; nothing else moves.
        response = self.client.post(VOUCH, {"public_profile_consent": "on"})
        self.assertEqual(response.status_code, 302)
        application.refresh_from_db()
        self.assertEqual(Application.objects.filter(user=user).count(), 1)
        self.assertEqual(application.state, Application.State.PENDING)
        self.assertEqual(application.vouch_bio, "First bio")
        self.assertIsNotNone(application.vouch_profile_consented_at)
        self.assertEqual(LearnerProfile.objects.get(user=user).about_me, "First bio")

    def test_unverified_member_saves_no_profile_until_confirmed(self):
        user = _person(
            "unverified", verified=False, about_me="Pending bio", x_url="https://x.com/pending"
        )
        self.client.force_login(user)
        response = self.client.post(VOUCH, CONSENT)
        intent = PendingIntent.objects.get(user=user)
        self.assertRedirects(
            response,
            reverse("onboarding:sent", args=[intent.public_id]),
            fetch_redirect_response=False,
        )
        self.assertFalse(Application.objects.exists())
        self.assertEqual(intent.answers, {"public_profile_consent": True})
        profile = LearnerProfile.objects.get(user=user)
        self.assertEqual(
            (profile.about_me, profile.x_url), ("Pending bio", "https://x.com/pending")
        )
        self.client.post(_confirm_last())
        # The request opens with the consent it carried; the join flow never
        # wrote the profile, which is exactly as the member left it.
        application = Application.objects.get(user=user)
        self.assertEqual(application.state, Application.State.PENDING)
        self.assertEqual(application.vouch_bio, "Pending bio")
        profile = LearnerProfile.objects.get(user=user)
        self.assertEqual(
            (profile.about_me, profile.x_url), ("Pending bio", "https://x.com/pending")
        )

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
