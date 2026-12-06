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
        self.assertNotContains(response, "csrfmiddlewaretoken")

        fragment = self.client.get(
            reverse("registration_providers_fragment", args=[self.campaign.slug])
        )
        self.assertContains(fragment, "Continue with Google")
        self.assertContains(fragment, "csrfmiddlewaretoken")
        self.assertIn("no-store", fragment["Cache-Control"])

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
