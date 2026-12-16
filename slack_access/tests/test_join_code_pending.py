"""The code-first intent: signup persistence, verification completion, sign-in resume.

Covers ``slack_access.join_code_pending``: the session carry (digest only),
the account-keyed pending row, and the three receivers -- ``user_signed_up``
persists the intent at signup, ``email_confirmed`` completes the join at
verification from any browser, ``user_logged_in`` auto-resumes only the
sign-in returning to the join-code page.
"""

from allauth.account.models import EmailAddress, EmailConfirmationHMAC
from django.contrib.auth import get_user_model
from django.test import Client, RequestFactory
from django.urls import reverse

from slack_access import join_code_pending
from slack_access.models import Application, SlackJoinCodeUse, SlackPendingCodeJoin
from slack_access.tests.test_join_code_views import (
    LOGIN_URL,
    PASSWORD,
    URL,
    carry,
    with_password,
)
from slack_access.tests.test_join_codes import CODE, JoinCodeBase

#: The signup that continues the join carries the account step's own next and
#: answers the profile the gated form asks (the optional links left blank).
SIGNUP_NEXT = URL
PROFILE_ANSWERS = {
    "certificate_name": "Ada Lovelace",
    "about_me": "Data engineer; learning stream processing.",
    "linkedin_url": "",
    "x_url": "",
    "personal_website_url": "",
}


def gated_signup(client, email, *, next_path=SIGNUP_NEXT, **extra):
    """A signup POST from the code-first account step; returns (user, response)."""
    password = "signup-pw-42"
    payload = {
        "email": email,
        "password1": password,
        "password2": password,
        "next": next_path,
        **PROFILE_ANSWERS,
        **extra,
    }
    response = client.post(reverse("account_signup"), payload)
    user = get_user_model().objects.get(emailaddress__email=email)
    return user, response


class CarryTests(JoinCodeBase):
    """The session carry: a digest and a rules flag, nothing else, ever."""

    def request(self):
        from django.test import RequestFactory

        from accounts.session_store import SessionStore

        request = RequestFactory().get("/")
        request.session = SessionStore()
        return request

    def test_remember_keeps_the_digest_only(self):
        request = self.request()
        join_code_pending.remember(request, code_row=self.code_row, rules_accepted=True)
        carry = request.session.get(join_code_pending.SESSION_KEY)
        self.assertEqual(carry["digest"], self.code_row.digest)
        self.assertEqual(carry["rules"], True)
        self.assertNotIn(CODE, str(carry))
        self.assertNotIn("DTCLIVE26", str(carry))

    def test_a_mangled_carry_is_ignored(self):
        session = self.client.session
        session[join_code_pending.SESSION_KEY] = {"digest": "ab" * 32}
        session.save()
        self.assertIsNone(join_code_pending.carried(self.client))
        session[join_code_pending.SESSION_KEY] = "nope"
        session.save()
        self.assertIsNone(join_code_pending.carried(self.client))
        session[join_code_pending.SESSION_KEY] = {"digest": 12, "rules": True}
        session.save()
        self.assertIsNone(join_code_pending.carried(self.client))
        session[join_code_pending.SESSION_KEY] = {"digest": "ab" * 32, "rules": "yes"}
        session.save()
        self.assertIsNone(join_code_pending.carried(self.client))


class SignupTests(JoinCodeBase):
    """The signup leg: the session intent persists for the account it belongs to."""

    def setUp(self):
        super().setUp()
        carry(self.client, self.code_row)

    def signup(self, email="dev+code-signup@dtcdev.click", **kwargs):
        user, response = gated_signup(self.client, email, **kwargs)
        self.assertEqual(response.status_code, 302)
        return user, response

    def test_a_signup_from_this_browser_keeps_the_intent(self):
        user, response = self.signup()
        # Mandatory verification: the signup ends at the verification-sent page.
        self.assertEqual(response["Location"], reverse("account_email_verification_sent"))
        row = SlackPendingCodeJoin.objects.get(user=user)
        self.assertEqual(row.digest, self.code_row.digest)
        self.assertTrue(row.rules_accepted)
        # A new account: the invitation waits for the shared profile too.
        self.assertTrue(row.profile_required)
        self.assertEqual(
            join_code_pending.carried(self.client),
            {"digest": self.code_row.digest, "rules": True},
        )

    def test_a_signup_without_the_intent_persists_nothing(self):
        self.client.logout()
        join_code_pending.forget(self.client)
        self.signup(email="dev+plain-signup@dtcdev.click")
        self.assertEqual(SlackPendingCodeJoin.objects.count(), 0)

    def test_an_ordinary_signup_after_an_abandoned_gate_binds_nothing(self):
        """The blocker: the code was entered, the gate abandoned, a plain signup follows.

        The session intent is still this browser's, but the signup carries no
        next to the join-code page: nothing binds, nothing completes on the
        verification, and the profile step asks nothing.
        """
        from courses.models.learner_profile import learner_profile_for

        user, response = self.signup(email="dev+abandoned@dtcdev.click", next_path="")
        self.assertEqual(response["Location"], reverse("account_email_verification_sent"))
        self.assertEqual(SlackPendingCodeJoin.objects.count(), 0)
        self.assertIsNone(learner_profile_for(user))
        # The verification, when it comes, completes nothing.
        address = EmailAddress.objects.get(user=user, email=user.email)
        with self.captureOnCommitCallbacks(execute=True):
            Client().post(
                reverse("account_confirm_email", args=[EmailConfirmationHMAC(address).key])
            )
        self.assertFalse(Application.objects.exists())
        self.assertEqual(self.deliveries().count(), 0)
        self.assertEqual(SlackPendingCodeJoin.objects.count(), 0)

    def test_a_social_signup_with_the_intent_requires_the_profile(self):
        """An OAuth auto-signup carries no POST next; the session intent governs it.

        The row still binds (the account step's signup road started here), and
        it is marked profile-required: no invitation before the saved profile.
        """
        from allauth.socialaccount.models import SocialLogin

        from accounts.session_store import SessionStore

        user = get_user_model().objects.create(email="dev+social@dtcdev.click")
        request = RequestFactory().get("/accounts/github/login/callback/")
        request.session = SessionStore()
        carry_data = {"digest": self.code_row.digest, "rules": True}
        request.session[join_code_pending.SESSION_KEY] = carry_data
        sociallogin = SocialLogin(user=user)
        sociallogin.state["next"] = URL
        join_code_pending.persist_signup_intent(
            None, request, user, sociallogin=sociallogin, email_verified=True
        )
        row = SlackPendingCodeJoin.objects.get(user=user)
        self.assertEqual(row.digest, self.code_row.digest)
        self.assertTrue(row.profile_required)

    def test_a_social_signup_without_the_intent_binds_nothing(self):
        from allauth.socialaccount.models import SocialLogin

        user = get_user_model().objects.create(email="dev+social-plain@dtcdev.click")
        request = RequestFactory().get("/accounts/github/login/callback/")
        from accounts.session_store import SessionStore

        request.session = SessionStore()
        sociallogin = SocialLogin(user=user)
        sociallogin.state["next"] = URL
        join_code_pending.persist_signup_intent(None, request, user, sociallogin=sociallogin)
        self.assertEqual(SlackPendingCodeJoin.objects.count(), 0)

    def test_a_social_signup_with_an_unrelated_destination_binds_nothing(self):
        from allauth.socialaccount.models import SocialLogin

        user = get_user_model().objects.create(email="dev+social-other@dtcdev.click")
        request = RequestFactory().get("/accounts/github/login/callback/")
        from accounts.session_store import SessionStore

        request.session = SessionStore()
        request.session[join_code_pending.SESSION_KEY] = {
            "digest": self.code_row.digest,
            "rules": True,
        }
        sociallogin = SocialLogin(user=user)
        sociallogin.state["next"] = "/community/"
        join_code_pending.persist_signup_intent(
            None, request, user, sociallogin=sociallogin, email_verified=True
        )
        self.assertEqual(SlackPendingCodeJoin.objects.count(), 0)


class ProfileResumeTests(JoinCodeBase):
    """A profile-required intent: the profile step is what waits, on every route."""

    def setUp(self):
        super().setUp()
        self.user = get_user_model().objects.create(email="dev+profile-resume@dtcdev.click")
        join_code_pending.persist_for_user(
            self.user, digest=self.code_row.digest, rules_accepted=True, profile_required=True
        )
        carry(self.client, self.code_row)
        self.client.force_login(self.user)

    def test_the_resume_page_sends_the_owing_account_to_the_profile_step(self):
        response = self.client.get(URL)
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse("account_welcome"), response["Location"])
        self.assertIn("next=%2Fcommunity%2Fslack%2Fjoin%2Fcode%2F", response["Location"])
        self.assertEqual(Application.objects.count(), 0)
        self.assertEqual(self.deliveries().count(), 0)

    def test_the_confirm_post_of_an_owing_account_approves_nothing(self):
        response = self.client.post(URL, {"resume": "1"})
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse("account_welcome"), response["Location"])
        self.assertEqual(Application.objects.count(), 0)
        self.assertEqual(self.deliveries().count(), 0)
        # The intent stays: the profile step returns to the page that completes it.
        self.assertTrue(SlackPendingCodeJoin.objects.filter(user=self.user).exists())

    def test_a_saved_profile_unblocks_the_one_click_confirm(self):
        from allauth.account.models import EmailAddress

        from courses.models.learner_profile import LearnerProfile
        from courses.services.learner_profile_gate import mark_profile_confirmed

        EmailAddress.objects.create(
            user=self.user, email=self.user.email, verified=True, primary=True
        )
        profile = LearnerProfile.objects.create(
            user=self.user, about_me="Data engineer; learning stream processing."
        )
        mark_profile_confirmed(profile)
        profile.save(update_fields=["about_me", "profile_confirmed_at"])
        response = self.client.get(URL)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Your code from earlier is applied")
        response = self.client.post(URL, {"resume": "1"})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], reverse("slack-access:application"))
        self.assertEqual(Application.objects.get(user=self.user).state, Application.State.APPROVED)
        self.assertEqual(self.deliveries().count(), 1)
        self.assertFalse(SlackPendingCodeJoin.objects.exists())


class VerificationTests(JoinCodeBase):
    """The verification leg: the join completes from any browser, server-side."""

    def setUp(self):
        super().setUp()
        carry(self.client, self.code_row)
        self.user, _ = self.signup_user("dev+verify-join@dtcdev.click")
        self.assertEqual(SlackPendingCodeJoin.objects.filter(user=self.user).count(), 1)

    def signup_user(self, email):
        self.client.post(
            reverse("account_signup"),
            {
                "email": email,
                "password1": "signup-pw-42",
                "password2": "signup-pw-42",
                "next": URL,
                **PROFILE_ANSWERS,
            },
        )
        return get_user_model().objects.get(emailaddress__email=email), None

    def confirm(self, client=None):
        address = EmailAddress.objects.get(user=self.user, email=self.user.email)
        key = EmailConfirmationHMAC(address).key
        verifier = client or Client()
        with self.captureOnCommitCallbacks(execute=True):
            response = verifier.post(reverse("account_confirm_email", args=[key]))
        address.refresh_from_db()
        self.assertTrue(address.verified)
        return response

    def test_confirming_the_address_completes_the_join_without_any_session(self):
        response = self.confirm()
        application = Application.objects.get(user=self.user)
        self.assertEqual(application.state, Application.State.APPROVED)
        self.assertEqual(application.approval_source, "join_code")
        self.assertEqual(self.deliveries().count(), 1)
        self.assertEqual(SlackJoinCodeUse.objects.get(application=application).state, "reserved")
        self.assertFalse(SlackPendingCodeJoin.objects.exists())
        self.assertNotIn(CODE, response.content.decode())

    def test_a_secondary_address_waiting_on_the_primary_keeps_the_row(self):
        secondary = EmailAddress.objects.create(
            user=self.user, email="dev+second@dtcdev.click", primary=False, verified=False
        )
        key = EmailConfirmationHMAC(secondary).key
        with self.captureOnCommitCallbacks(execute=True):
            Client().post(reverse("account_confirm_email", args=[key]))
        secondary.refresh_from_db()
        self.assertTrue(secondary.verified)
        # The account's own address is still unverified: the join cannot
        # complete, the row stays for the primary confirmation.
        row = SlackPendingCodeJoin.objects.get(user=self.user)
        self.assertEqual(row.digest, self.code_row.digest)
        self.assertEqual(Application.objects.count(), 0)
        self.assertEqual(self.deliveries().count(), 0)
        self.confirm()
        self.assertEqual(Application.objects.get(user=self.user).state, Application.State.APPROVED)

    def test_a_code_that_died_while_waiting_closes_the_intent(self):
        self.disable(self.code_row)
        response = self.confirm()
        self.assertFalse(SlackPendingCodeJoin.objects.exists())
        self.assertEqual(Application.objects.count(), 0)
        self.assertEqual(self.deliveries().count(), 0)
        self.assertNotIn(CODE, response.content.decode())

    def test_replay_of_the_same_confirmation_is_idempotent(self):
        self.confirm()
        self.assertEqual(Application.objects.get(user=self.user).state, Application.State.APPROVED)
        self.assertEqual(self.deliveries().count(), 1)
        self.confirm()
        self.assertEqual(Application.objects.get(user=self.user).state, Application.State.APPROVED)
        self.assertEqual(self.deliveries().count(), 1)

    def test_a_profile_required_account_is_not_invited_by_verification_alone(self):
        """Both gates on a new account: the verified address and the saved profile."""
        user = get_user_model().objects.create(email="dev+profile-gate@dtcdev.click")
        join_code_pending.persist_for_user(
            user, digest=self.code_row.digest, rules_accepted=True, profile_required=True
        )
        address = EmailAddress.objects.create(
            user=user, email=user.email, verified=False, primary=True
        )
        with self.captureOnCommitCallbacks(execute=True):
            response = Client().post(
                reverse("account_confirm_email", args=[EmailConfirmationHMAC(address).key])
            )
        address.refresh_from_db()
        self.assertTrue(address.verified)
        # Verified, but the profile is still owed: nothing approved, nothing sent.
        self.assertFalse(Application.objects.exists())
        self.assertEqual(self.deliveries().count(), 0)
        row = SlackPendingCodeJoin.objects.get(user=user)
        self.assertTrue(row.profile_required)
        self.assertNotIn(CODE, response.content.decode())

    def test_the_profile_step_completes_the_join_once_saved(self):
        """The welcome profile save of a profile-required, verified account completes it."""
        user = get_user_model().objects.create(email="dev+profile-save@dtcdev.click")
        join_code_pending.persist_for_user(
            user, digest=self.code_row.digest, rules_accepted=True, profile_required=True
        )
        EmailAddress.objects.create(user=user, email=user.email, verified=True, primary=True)
        client = Client()
        client.force_login(user)
        response = client.post(
            reverse("account_welcome"),
            {
                "certificate_name": "Ada Lovelace",
                "about_me": "Data engineer; learning stream processing.",
                "next": URL,
            },
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], URL)
        application = Application.objects.get(user=user)
        self.assertEqual(application.state, Application.State.APPROVED)
        self.assertEqual(self.deliveries().count(), 1)
        self.assertFalse(SlackPendingCodeJoin.objects.filter(user=user).exists())
        self.assertTrue(SlackPendingCodeJoin.objects.filter(user=self.user).exists())
        self.assertIsNone(join_code_pending.carried(client))
        # The join-code page greets the saving browser with the invitation.
        page = client.get(URL)
        self.assertContains(page, "Your invitation is ready")

    def test_the_profile_step_of_an_unverified_account_waits_for_the_address(self):
        """The profile saves before the address confirms; verification completes it."""
        user = get_user_model().objects.create(email="dev+profile-first@dtcdev.click")
        join_code_pending.persist_for_user(
            user, digest=self.code_row.digest, rules_accepted=True, profile_required=True
        )
        address = EmailAddress.objects.create(
            user=user, email=user.email, verified=False, primary=True
        )
        client = Client()
        client.force_login(user)
        response = client.post(
            reverse("account_welcome"),
            {
                "certificate_name": "Ada Lovelace",
                "about_me": "Data engineer; learning stream processing.",
                "next": URL,
            },
        )
        self.assertEqual(response.status_code, 302)
        self.assertFalse(Application.objects.exists())
        self.assertEqual(self.deliveries().count(), 0)
        self.assertTrue(SlackPendingCodeJoin.objects.filter(user=user).exists())
        # The confirmation, in any browser, is what issues the invitation.
        with self.captureOnCommitCallbacks(execute=True):
            Client().post(
                reverse("account_confirm_email", args=[EmailConfirmationHMAC(address).key])
            )
        self.assertEqual(Application.objects.get(user=user).state, Application.State.APPROVED)
        self.assertEqual(self.deliveries().count(), 1)
        self.assertFalse(SlackPendingCodeJoin.objects.filter(user=user).exists())
        self.assertTrue(SlackPendingCodeJoin.objects.filter(user=self.user).exists())


class SignInResumeTests(JoinCodeBase):
    """Only the sign-in returning to the join-code page resumes the intent."""

    def setUp(self):
        super().setUp()
        self.user = with_password(self.person("signin-resume"))
        carry(self.client, self.code_row)

    def sign_in(self, *, next_path=URL):
        data = {"login": self.user.email, "password": PASSWORD}
        if next_path is not None:
            data["next"] = next_path
        return self.client.post(LOGIN_URL, data)

    def test_the_code_route_sign_in_completes_the_join(self):
        response = self.sign_in()
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], URL)
        application = Application.objects.get(user=self.user)
        self.assertEqual(application.state, Application.State.APPROVED)
        self.assertEqual(self.deliveries().count(), 1)
        self.assertIsNone(join_code_pending.carried(self.client))
        page = self.client.get(URL)
        self.assertContains(page, "Your invitation is ready")
        self.assertEqual(page.status_code, 200)

    def test_a_profile_owing_account_is_not_resumed_by_the_sign_in(self):
        """No bypass through the login signal: the profile step waits."""
        SlackPendingCodeJoin.objects.create(
            user=self.user,
            digest=self.code_row.digest,
            rules_accepted=True,
            profile_required=True,
        )
        response = self.sign_in()
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], URL)
        self.assertEqual(Application.objects.count(), 0)
        self.assertEqual(self.deliveries().count(), 0)
        # The intent survives for the account, and the page sends the person
        # to the profile step on return.
        self.assertTrue(SlackPendingCodeJoin.objects.filter(user=self.user).exists())
        page = self.client.get(URL)
        self.assertEqual(page.status_code, 302)
        self.assertIn(reverse("account_welcome"), page["Location"])
        self.assertEqual(Application.objects.count(), 0)

    def test_a_sign_in_for_another_destination_does_not_resume(self):
        response = self.sign_in(next_path="/courses/")
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], "/courses/")
        self.assertEqual(Application.objects.count(), 0)
        self.assertEqual(self.deliveries().count(), 0)
        self.assertEqual(
            join_code_pending.carried(self.client),
            {"digest": self.code_row.digest, "rules": True},
        )
        # The page itself still asks for the one confirm; no GET completes it.
        page = self.client.get(URL)
        self.assertContains(page, "Your code from earlier is applied")
        self.assertEqual(Application.objects.count(), 0)

    def test_a_broken_completion_never_breaks_the_sign_in(self):
        from unittest.mock import patch

        with patch(
            "slack_access.join_code_pending.complete",
            side_effect=RuntimeError("boom"),
        ):
            response = self.sign_in()
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], URL)
        # The sign-in survived; the page still offers the confirm on return.
        self.assertEqual(
            join_code_pending.carried(self.client),
            {"digest": self.code_row.digest, "rules": True},
        )
        page = self.client.get(URL)
        self.assertContains(page, "Your code from earlier is applied")
        self.assertEqual(Application.objects.count(), 0)
