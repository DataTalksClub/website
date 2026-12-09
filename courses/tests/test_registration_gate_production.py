"""The new visitor's registration form under production's sign-in configuration.

Production closes email/password signup (``accounts.auth.AccountAdapter``) and
lets a social sign-in with no matching member create the account.  The
registration section never links to the closed signup form: a new visitor
registers with the one form (the confirm link creates the account), and the
configured Google/GitHub/Slack buttons arrive from an uncached fragment so the
course page itself stays cacheable.
"""

from django.core.cache import cache
from django.test import override_settings
from django.urls import reverse

from accounts.tests.provider_fixtures import ALL_PROVIDERS, configure_site_providers
from courses.tests.registration_campaign_base import RegistrationCampaignBase


@override_settings(REGISTRATION_REQUIRES_ACCOUNT=True, ENVIRONMENT="production")
class ProductionRegistrationGateTests(RegistrationCampaignBase):
    def setUp(self):
        super().setUp()
        cache.delete("available_providers")
        self.addCleanup(cache.delete, "available_providers")

    def test_the_form_offers_providers_through_the_fragment_and_sign_in_with_next(self):
        configure_site_providers(*ALL_PROVIDERS)
        campaign_url = self.campaign_url()

        response = self.client.get(campaign_url)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'data-registration-state="new_visitor"')
        self.assertContains(response, f"{reverse('login')}?next={campaign_url}")
        self.assertContains(
            response,
            reverse("registration_providers_fragment", args=[self.campaign.slug]),
        )
        self.assertNotContains(response, '<input type="hidden" name="csrfmiddlewaretoken"')
        self.assertNotIn("csrftoken", response.cookies)

        fragment = self.client.get(
            reverse("registration_providers_fragment", args=[self.campaign.slug])
        )
        self.assertContains(fragment, "Continue with Google")
        self.assertNotContains(fragment, '<input type="hidden" name="csrfmiddlewaretoken"')
        self.assertNotIn("csrftoken", fragment.cookies)
        # No token and no viewer state: shared by clean anonymous fetches
        # (intake 59a84e14); the token comes from the lazy endpoint below.
        self.assertEqual(fragment["Cache-Control"], "public, max-age=300")

        csrf_client = self.client_class(enforce_csrf_checks=True)
        csrf_response = csrf_client.get(reverse("registration_csrf_token"))
        self.assertEqual(csrf_response.status_code, 200)
        self.assertIn("no-store", csrf_response["Cache-Control"])
        self.assertIn("csrftoken", csrf_response.cookies)
        token = csrf_response.json()["csrfToken"]
        self.assertTrue(token)

        oauth_post = csrf_client.post(
            f"/accounts/google/login/?next={campaign_url}%23register",
            data={"csrfmiddlewaretoken": token},
        )
        self.assertEqual(oauth_post.status_code, 302)

    def test_signup_page_names_only_the_configured_providers(self):
        configure_site_providers(("github", "GitHub"))

        response = self.client.get(f"{reverse('account_signup')}?next={self.campaign_url()}")

        self.assertContains(response, "Continue with GitHub")
        self.assertNotContains(response, "Continue with Google")

    def test_without_providers_the_email_form_still_works(self):
        response = self.client.get(self.campaign_url())

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'name="email"')
        self.assertNotContains(
            response, reverse("registration_providers_fragment", args=[self.campaign.slug])
        )
        self.assertNotContains(response, "Signing in isn't available right now")
