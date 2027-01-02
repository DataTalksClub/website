from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from allauth.socialaccount.models import SocialAccount, SocialApp, SocialToken
from allauth.socialaccount.providers.oauth2.client import OAuth2Error
from django.core.cache import cache
from django.test import override_settings
from django.urls import reverse

from accounts.auth import ConsolidatingSocialAccountAdapter
from accounts.linkedin.views import ISSUER, USERINFO_URL
from accounts.models import User
from accounts.tests.provider_fixtures import configure_site_providers
from accounts.tests.test_imported_account_social_matching import (
    SYNTHETIC_ACCESS_TOKEN,
    ImportedAccountSignInTestCase,
    _FakeResponse,
)

OIDC_SCOPES = ["openid", "profile", "email"]
SUBJECT = "synthetic-linkedin-subject"
MEMBER_EMAIL = "linkedin-member@example.test"


class LinkedInOIDCTests(ImportedAccountSignInTestCase):
    def setUp(self):
        super().setUp()
        configure_site_providers(("linkedin", "LinkedIn"))
        cache.clear()
        self.token_exchange = self.enterContext(
            patch(
                "allauth.socialaccount.providers.oauth2.client.OAuth2Client.get_access_token",
                return_value={"access_token": SYNTHETIC_ACCESS_TOKEN, "id_token": "fixture-jwt"},
            )
        )
        self.validate_id_token = self.enterContext(
            patch(
                "accounts.linkedin.views.jwtkit.verify_and_decode",
                return_value={"sub": SUBJECT, "iat": 1798840800, "exp": 1798844400},
            )
        )
        pooled_session = self.enterContext(
            patch.object(ConsolidatingSocialAccountAdapter, "get_requests_session")
        )
        self.session = pooled_session.return_value.__enter__.return_value
        self.profile = {"sub": SUBJECT, "email": MEMBER_EMAIL, "email_verified": True}
        self.session.get.side_effect = lambda *args, **kwargs: _FakeResponse(self.profile)

    def _start(self, *, suffix="?next=/courses"):
        response = self.client.post(f"{reverse('linkedin_login')}{suffix}", secure=True)
        self.assertEqual(response.status_code, 302)
        target = urlsplit(response["Location"])
        self.assertEqual(target.hostname, "www.linkedin.com")
        self.assertEqual(target.path, "/oauth/v2/authorization")
        return parse_qs(target.query)

    def _callback(self, **query):
        return self.client.get(reverse("linkedin_callback"), query, secure=True)

    def _sign_in(self):
        query = self._start()
        return self._callback(code="fixture-code", state=query["state"][0])

    def _assert_stored_identity(self):
        account = SocialAccount.objects.get(provider="linkedin", uid=SUBJECT)
        self.assertEqual(account.user.email, MEMBER_EMAIL)
        self.assertTrue(account.user.emailaddress_set.get(email=MEMBER_EMAIL).verified)
        self.assertFalse(SocialToken.objects.filter(account=account).exists())
        self.assertNotIn(SYNTHETIC_ACCESS_TOKEN, str(account.extra_data))
        self.assertNotIn("fixture-jwt", str(account.extra_data))
        return account

    def test_configured_provider_uses_canonical_callback_and_oidc_scopes(self):
        page = self.client.get(reverse("account_login"), secure=True)
        self.assertContains(page, "Continue with LinkedIn")
        csp = page.headers["Content-Security-Policy"]
        form_action = next(part for part in csp.split(";") if "form-action" in part)
        self.assertIn("https://www.linkedin.com", form_action)
        query = self._start(suffix="?scope=ignored&auth_params=state%3Dforged")
        self.assertNotEqual(query["state"], ["forged"])
        self.assertEqual(query["response_type"], ["code"])
        self.assertEqual(set(query["scope"][0].split()), set(OIDC_SCOPES))
        self.assertEqual(
            query["redirect_uri"], ["https://testserver/accounts/linkedin/login/callback/"]
        )

    def test_verified_email_creates_account_and_stores_subject(self):
        response = self._sign_in()
        self.assertEqual(response.status_code, 302)
        destination = urlsplit(response["Location"])
        self.assertEqual(destination.path, "/accounts/welcome/")
        self.assertEqual(parse_qs(destination.query)["next"], ["/courses"])
        self.assertEqual(self.validate_id_token.call_args.kwargs["issuer"], ISSUER)
        self.assertEqual(
            self.validate_id_token.call_args.kwargs["audience"], "test-linkedin-client-id"
        )
        account = self._assert_stored_identity()
        self.assertEqual(
            account.extra_data,
            {"sub": SUBJECT, "email": MEMBER_EMAIL, "email_verified": True},
        )
        self.session.get.assert_called_once_with(
            USERINFO_URL,
            headers={
                "Authorization": f"Bearer {SYNTHETIC_ACCESS_TOKEN}",
                "Accept": "application/json",
            },
            allow_redirects=False,
        )

    def test_verified_email_matches_imported_account(self):
        user = self.imported_user(email=MEMBER_EMAIL)
        self.assertEqual(self._sign_in().status_code, 302)
        self.assertEqual(self.client.session["_auth_user_id"], str(user.pk))
        self.assertEqual(User.objects.filter(email=MEMBER_EMAIL).count(), 1)
        self._assert_stored_identity()

    @override_settings(ALLOWED_HOSTS=["dev.datatalks.club"])
    def test_opt_in_on_staging_records_complete_redacted_profile_shapes(self):
        app = SocialApp.objects.get(provider="linkedin")
        app.settings = {"capture_oidc_profile_shape": True}
        app.save(update_fields=["settings"])
        self.client.defaults["HTTP_HOST"] = "dev.datatalks.club"
        self.validate_id_token.return_value.update(
            {
                "iss": ISSUER,
                "aud": "test-linkedin-client-id",
                "sid": "synthetic-private-session-id",
                "email_verified": True,
            }
        )
        self.profile.update(
            {
                "picture": "https://example.test/member-picture",
                "verification_status": "VERIFIED",
                "identity": {"status": "sensitive-unrecognized-text", "done": False},
                "unfamiliar": [None, 42, "sensitive-list-value"],
            }
        )

        self.assertEqual(self._sign_in().status_code, 302)
        observation = self._assert_stored_identity().extra_data["oidc_profile_shape"]
        self.assertEqual(
            observation,
            {
                "id_token": {
                    "sub": {"type": "string"},
                    "iat": {"type": "number"},
                    "exp": {"type": "number"},
                    "iss": {"type": "string"},
                    "aud": {"type": "string"},
                    "sid": {"type": "string"},
                    "email_verified": {"type": "boolean", "value": True},
                },
                "userinfo": {
                    "sub": {"type": "string"},
                    "email": {"type": "string"},
                    "email_verified": {"type": "boolean", "value": True},
                    "picture": {"type": "string"},
                    "verification_status": {"type": "string", "value": "VERIFIED"},
                    "identity": {
                        "status": {"type": "string"},
                        "done": {"type": "boolean", "value": False},
                    },
                    "unfamiliar": [{"type": "null"}, {"type": "number"}, {"type": "string"}],
                },
            },
        )

    @override_settings(ALLOWED_HOSTS=["datatalks.club"])
    def test_opt_in_does_not_capture_on_production(self):
        app = SocialApp.objects.get(provider="linkedin")
        app.settings = {"capture_oidc_profile_shape": True}
        app.save(update_fields=["settings"])
        self.client.defaults["HTTP_HOST"] = "datatalks.club"

        self.assertEqual(self._sign_in().status_code, 302)
        self.assertNotIn("oidc_profile_shape", self._assert_stored_identity().extra_data)

    def test_false_missing_and_string_verification_do_not_link(self):
        self.imported_user(email=MEMBER_EMAIL)
        for flag in (False, None, "true"):
            with self.subTest(flag=flag):
                self.profile["email_verified"] = flag
                if flag is None:
                    self.profile.pop("email_verified")
                self.assertEqual(self._sign_in().status_code, 409)
                self.assertNotIn("_auth_user_id", self.client.session)
                self.assertFalse(SocialAccount.objects.filter(provider="linkedin").exists())

    def test_subject_mismatch_or_invalid_id_token_does_not_sign_in(self):
        self.profile["sub"] = "different-linkedin-subject"
        self._sign_in()
        self.validate_id_token.side_effect = OAuth2Error("invalid signature")
        self._sign_in()
        self.assertNotIn("_auth_user_id", self.client.session)
        self.assertFalse(SocialAccount.objects.filter(provider="linkedin").exists())
        self.assertEqual(self.session.get.call_count, 1)

    def test_invalid_state_and_cancel_do_not_exchange_a_token(self):
        state = self._start()["state"][0]
        self._callback(code="fixture-code", state="invalid")
        self._callback(error="access_denied", state=state)
        self.token_exchange.assert_not_called()
        self.assertFalse(SocialAccount.objects.filter(provider="linkedin").exists())

    def test_signed_in_member_connects_linkedin_to_existing_account(self):
        user = self.imported_user(email=MEMBER_EMAIL)
        self.client.force_login(user)
        state = self._start(suffix="?process=connect")["state"][0]
        self.assertEqual(self._callback(code="fixture-code", state=state).status_code, 302)
        self.assertEqual(SocialAccount.objects.get(provider="linkedin", uid=SUBJECT).user, user)
