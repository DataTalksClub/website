"""The Slack code-first join's signup step: the community profile asked on the signup form.

The gate (``accounts.services.code_signup_profile.is_code_join_signup``) is
the explicit ``next`` to the join-code page **plus** a valid pending intent
in this browser's session (``slack_access.join_code_pending``).  Open, the
signup form asks the community name, the short bio and the public profile
links -- the shared ``LearnerProfile`` fields -- and writes them to the one
profile row before the confirmation email goes out.  Closed, the signup is
exactly the signup every other flow gets, and nothing is written to the
profile at signup time.
"""

from __future__ import annotations

from allauth.account.models import EmailAddress
from community_base.mail.models import EmailDelivery
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.http.response import HttpResponseBase
from django.test import TestCase
from django.urls import reverse

from courses.models.learner_profile import learner_profile_for

User = get_user_model()

EMAIL = "code-signup-1@example.invalid"
PASSWORD = "a-sufficiently-long-password-1"

JOIN_CODE_PATH = reverse("slack-access:join-code")

PROFILE_VALUES = {
    "certificate_name": "Ada Lovelace",
    "about_me": "Data engineer; learning stream processing.",
}


class CodeSignupProfileGateTests(TestCase):
    """The gate: profile fields only for the code-first signup, nowhere else."""

    def setUp(self) -> None:
        super().setUp()
        # allauth's confirmation cooldown and rate limits live in the cache;
        # the tests share one address, so a cold cache per test keeps the
        # mail assertions honest (the password-accounts suite's rule).
        cache.clear()

    def _set_intent(self) -> None:
        from slack_access.join_code_pending import SESSION_KEY

        session = self.client.session
        session[SESSION_KEY] = {"digest": "0" * 64, "rules": True}
        session.save()

    def _signup_url(self) -> str:
        return f"{reverse('account_signup')}?next={JOIN_CODE_PATH}"

    def _plain_payload(self) -> dict[str, str]:
        return {"email": EMAIL, "password1": PASSWORD, "password2": PASSWORD}

    def test_plain_signup_asks_nothing_and_writes_no_profile(self) -> None:
        response = self.client.get(reverse("account_signup"))
        self.assertNotContains(response, 'name="certificate_name"')
        self.assertNotContains(response, 'name="about_me"')
        response = self.client.post(reverse("account_signup"), self._plain_payload())
        self.assertRedirects(response, "/accounts/confirm-email/", fetch_redirect_response=False)
        user = User.objects.get(email=EMAIL)
        self.assertIsNone(learner_profile_for(user))
        # ...and a signup entered from an unrelated deep link asks nothing either.
        response = self.client.get(reverse("account_signup"), {"next": "/courses/?utm=1"})
        self.assertNotContains(response, 'name="about_me"')

    def test_join_code_next_without_intent_asks_nothing(self) -> None:
        """A hand-made next to the join-code page without the session intent."""

        self.client.get(reverse("account_signup"), {"next": JOIN_CODE_PATH})
        response = self.client.post(
            reverse("account_signup"), {**self._plain_payload(), "next": JOIN_CODE_PATH}
        )
        # The signup itself is exactly the every-flow signup: credentials
        # accepted, confirmation email, no profile asked, none written.
        self.assertRedirects(response, "/accounts/confirm-email/", fetch_redirect_response=False)
        user = User.objects.get(email=EMAIL)
        self.assertIsNone(learner_profile_for(user))

    def test_intent_without_next_asks_nothing(self) -> None:
        """A session intent alone (the person typed the signup URL) asks nothing."""

        self._set_intent()
        response = self.client.get(reverse("account_signup"))
        self.assertNotContains(response, 'name="about_me"')

    def test_malformed_intent_asks_nothing(self) -> None:
        """A session value the pending module would not carry closes the gate."""

        session = self.client.session
        session["slack_join_code_pending"] = {"digest": "x", "rules": "yes"}
        session.save()
        response = self.client.get(reverse("account_signup"), {"next": JOIN_CODE_PATH})
        self.assertNotContains(response, 'name="about_me"')

    def test_gate_is_open_only_with_next_and_intent(self) -> None:
        self._set_intent()
        response = self.client.get(self._signup_url())
        self.assertContains(response, 'name="certificate_name"')
        self.assertContains(response, 'name="about_me"')
        self.assertNotContains(response, 'name="linkedin_url"')
        self.assertNotContains(response, 'name="x_url"')
        self.assertNotContains(response, 'name="personal_website_url"')
        self.assertNotContains(response, 'placeholder="Your name for certificates"')


class CodeSignupProfileSubmitTests(TestCase):
    """A gated signup: validation, persistence, the confirmation email intact."""

    def setUp(self) -> None:
        super().setUp()
        from slack_access.join_code_pending import SESSION_KEY

        cache.clear()
        session = self.client.session
        session[SESSION_KEY] = {"digest": "0" * 64, "rules": True}
        session.save()

    def _post(self, **overrides) -> HttpResponseBase:
        payload = {
            "email": EMAIL,
            "password1": PASSWORD,
            "password2": PASSWORD,
            "next": JOIN_CODE_PATH,
            **PROFILE_VALUES,
            **overrides,
        }
        return self.client.post(reverse("account_signup"), payload)

    def test_valid_gated_signup_persists_the_profile_before_verification(self) -> None:
        response = self._post()

        self.assertRedirects(response, "/accounts/confirm-email/", fetch_redirect_response=False)
        user = User.objects.get(email=EMAIL)
        self.assertFalse(EmailAddress.objects.get(user=user).verified)
        profile = learner_profile_for(user)
        assert profile is not None
        self.assertEqual(profile.certificate_name, "Ada Lovelace")
        self.assertEqual(profile.about_me, PROFILE_VALUES["about_me"])
        self.assertFalse(profile.linkedin_url)
        self.assertFalse(profile.x_url)
        self.assertFalse(profile.personal_website_url)
        self.assertIsNotNone(profile.profile_confirmed_at)
        # The confirmation email went out after the profile write.
        self.assertEqual(
            list(
                EmailDelivery.objects.filter(recipient_email=EMAIL)
                .order_by("created_at")
                .values_list("purpose", flat=True)
            ),
            ["account-verify-email"],
        )

    def test_missing_bio_refuses_the_signup_and_writes_nothing(self) -> None:
        response = self._post(about_me="")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Add a short bio.")
        self.assertFalse(User.objects.filter(email=EMAIL).exists())
        self.assertEqual(EmailDelivery.objects.filter(recipient_email=EMAIL).count(), 0)

    def test_missing_name_refuses_the_signup(self) -> None:
        response = self._post(certificate_name="")
        self.assertEqual(response.status_code, 200)
        self.assertFalse(User.objects.filter(email=EMAIL).exists())

    def test_links_posted_are_ignored_and_not_saved(self) -> None:
        response = self._post(
            linkedin_url="https://www.linkedin.com/in/ada-lovelace/",
            x_url="https://x.com/ada_lovelace",
            personal_website_url="https://ada.example.invalid",
        )
        self.assertRedirects(response, "/accounts/confirm-email/", fetch_redirect_response=False)
        profile = learner_profile_for(User.objects.get(email=EMAIL))
        assert profile is not None
        self.assertEqual(profile.certificate_name, "Ada Lovelace")
        self.assertEqual(profile.about_me, PROFILE_VALUES["about_me"])
        self.assertFalse(profile.linkedin_url)
        self.assertFalse(profile.x_url)
        self.assertFalse(profile.personal_website_url)

    def test_name_whitespace_collapses_the_way_signup_collapses_it(self) -> None:
        self._post(certificate_name="  Ada   Lovelace ")
        profile = learner_profile_for(User.objects.get(email=EMAIL))
        assert profile is not None
        self.assertEqual(profile.certificate_name, "Ada Lovelace")
