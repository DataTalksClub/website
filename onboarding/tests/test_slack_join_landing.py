"""Join Slack on the public /slack landing (intake 2955fb98, ac_revisions 4 and 5).

Synthetic accounts only. The plain landing stays one shared page; the join
state is private to the viewer; there is no anonymous form; the retired
/onboarding/slack/ URL is a plain 404; every internal producer opens /slack.
"""

from datetime import timedelta

from allauth.account.models import EmailAddress
from django.contrib.auth import get_user_model
from django.core import signing
from django.test import Client, TestCase, override_settings
from django.utils import timezone

from courses.models.learner_profile import LearnerProfile
from onboarding import entry
from onboarding.models import PendingIntent
from partners.models import PartnerCode
from slack_access import services
from slack_access.existing_member import WORKSPACE_URL
from slack_access.models import Application, Membership, RosterMember

User = get_user_model()
WORKSPACE = "TSYNTHJOIN"
JOIN = "/slack?join=1"
BIO = "A private synthetic bio 7f3a"
SIGN_IN = "/accounts/login/?next=%2Fslack%3Fjoin%3D1%23join"
SIGN_UP = "/accounts/signup/?next=%2Fslack%3Fjoin%3D1%23join"


def _person(name, **profile):
    user = User.objects.create_user(username=f"join-{name}", email=f"dev+join-{name}@dtcdev.click")
    EmailAddress.objects.create(user=user, email=user.email, verified=True, primary=True)
    if profile:
        LearnerProfile.objects.update_or_create(user=user, defaults=profile)
    return user


class RetiredOnboardingSlackTests(TestCase):
    def test_old_url_is_a_plain_404_for_get_and_post(self):
        for client in (Client(), Client(enforce_csrf_checks=True)):
            for method in ("get", "post", "head"):
                with self.subTest(method=method, csrf=client.handler.enforce_csrf_checks):
                    response = getattr(client, method)("/onboarding/slack/")
                    self.assertEqual(response.status_code, 404)
                    self.assertNotIn("Location", response)
        self.client.force_login(_person("retired"))
        response = self.client.post("/onboarding/slack/?partner=X", {"about_me": "x"})
        self.assertEqual(response.status_code, 404)
        self.assertNotIn("Location", response)
        self.assertFalse(PendingIntent.objects.exists())

    def test_other_onboarding_actions_still_resolve(self):
        self.assertEqual(self.client.get("/onboarding/newsletter/").status_code, 200)

    def test_slack_begin_goes_to_the_landing(self):
        from django.test import RequestFactory

        request = RequestFactory().get("/")
        request.session = {}  # type: ignore[assignment]
        response = entry.begin(request, "slack", context={})
        self.assertEqual(response["Location"], "/slack?join=1#join")

    def test_every_other_join_link_opens_the_landing(self):
        """Email buttons and onboarding pages send a Join click to /slack, never to a form page."""
        from course_management.public_urls import slack_join_url as email_join_url
        from courses.views.cohort_setup import slack_join_url as checklist_join_url
        from onboarding import services as onboarding_services

        self.assertTrue(email_join_url().endswith("/slack?join=1#join"))
        self.assertEqual(checklist_join_url(), "/slack?join=1#join")
        self.assertEqual(
            onboarding_services.slack_join_url(),
            f"{onboarding_services.site_url()}/slack?join=1#join",
        )
        # The Slack request's own follow-up still opens the request page.
        self.assertTrue(onboarding_services.slack_request_url().endswith("/community/slack/"))
        # The confirmation page's unusable-link state (a 404 page that still
        # explains itself) offers the landing's join section.
        response = self.client.get("/onboarding/confirm/not-a-real-token/")
        self.assertEqual(response.status_code, 404)
        self.assertContains(
            response, 'href="/slack?join=1#join">Join DataTalks.Club Slack', status_code=404
        )
        self.assertNotContains(response, 'href="/community/slack/"', status_code=404)


class SlackLandingJoinTests(TestCase):
    def setUp(self):
        self.landing = self.client.get("/slack")
        if self.landing.status_code == 404:
            self.skipTest("The Slack landing record is not seeded in this database.")

    def assert_private(self, response):
        self.assertIn("no-store", response["Cache-Control"])
        self.assertIn("private", response["Cache-Control"])
        self.assertIn("Cookie", response["Vary"])
        self.assertEqual(response["X-Robots-Tag"], "noindex, nofollow")

    def test_signed_out_landing_is_shared_with_two_ways_to_join(self):
        response = self.landing
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("no-store", response.get("Cache-Control", ""))
        self.assertNotContains(response, "csrfmiddlewaretoken")
        self.assertNotContains(response, 'data-slack-join="')
        # Intake beac9f0a: one primary action in the banner; existing users
        # sign in from the site header or the login page, not beside it.
        self.assertNotContains(response, f'href="{SIGN_IN}">Sign in</a>')
        self.assertContains(response, f'href="{SIGN_UP}">Create a free account</a>')
        self.assertNotContains(response, ">Join Slack<")
        self.assertContains(response, 'id="member-vouch"')
        self.assertContains(response, 'id="linkedin-verification"')

    def test_signed_out_join_state_has_no_form(self):
        response = self.client.get(JOIN + "&invite=synthetic-token&partner=SYNTH-JOIN")
        self.assert_private(response)
        self.assertContains(response, 'data-slack-join="signin"')
        self.assertNotContains(response, '<div class="slack-hero-actions')
        self.assertNotContains(response, '<form method="post"')
        self.assertNotContains(response, "Short bio")
        # Both ways back keep the link's own context.
        self.assertContains(response, "next=%2Fslack%3Fjoin%3D1%26invite%3Dsynthetic-token")
        self.assertContains(response, "partner%3DSYNTH-JOIN%23join")
        self.assertContains(response, "/accounts/signup/?next=")

    def test_signed_in_landing_offers_the_join_section(self):
        self.client.force_login(_person("plain"))
        response = self.client.get("/slack")
        self.assertContains(response, 'href="/slack?join=1#join">Join Slack')
        self.assertNotContains(response, "Create a free account")

    def test_signed_in_join_state_is_prefilled_and_never_shared(self):
        user = _person("prefill", about_me=BIO, x_url="https://x.com/join_prefill")
        self.client.force_login(user)
        response = self.client.get(JOIN)
        self.assert_private(response)
        self.assertContains(response, 'data-slack-join="form"')
        self.assertContains(response, 'action="/slack?join=1#join"')
        self.assertContains(response, "csrfmiddlewaretoken")
        self.assertContains(response, BIO)
        self.assertContains(response, 'value="https://x.com/join_prefill"')
        plain = self.client.get("/slack")
        self.assertNotContains(plain, BIO)
        self.assertNotContains(plain, "csrfmiddlewaretoken")
        self.client.logout()
        self.assertNotContains(self.client.get("/slack"), BIO)
        self.assertNotContains(self.client.get(JOIN), BIO)

    def test_existing_request_shows_its_status_not_a_new_form(self):
        user = _person("applicant")
        services.apply(user)
        self.client.force_login(user)
        response = self.client.get(JOIN)
        self.assertContains(response, 'data-slack-join="application"')
        self.assertContains(response, "Status: Awaiting approval")
        self.assertContains(response, 'href="/community/slack/"')
        self.assertNotContains(response, "Short bio")

    @override_settings(SLACK_WORKSPACE_ID=WORKSPACE)
    def test_current_member_sees_workspace_access(self):
        user = _person("member")
        membership = Membership.objects.create(user=user, slack_user_id="UJOIN001")
        RosterMember.objects.create(
            workspace_id=WORKSPACE,
            slack_user_id="UJOIN001",
            membership=membership,
            slack_state="active",
            baseline_validated=True,
            state_source="roster",
            state_recorded_at=timezone.now(),
        )
        self.client.force_login(user)
        response = self.client.get(JOIN)
        self.assert_private(response)
        self.assertContains(response, 'data-slack-join="member"')
        self.assertContains(response, f'href="{WORKSPACE_URL}"')
        self.assertNotContains(response, "Short bio")
        self.assertFalse(Application.objects.filter(user=user).exists())

    def test_request_page_entry_redirects_with_its_context(self):
        for query, target in (
            ("?invite=synthetic-token", "/slack?join=1&invite=synthetic-token#join"),
            ("?partner=SYNTH-JOIN", "/slack?join=1&partner=SYNTH-JOIN#join"),
            ("?code=SYNTH-JOIN", "/slack?join=1&code=SYNTH-JOIN#join"),
            ("", "/slack?join=1#join"),
        ):
            with self.subTest(query=query):
                response = self.client.get("/community/slack/" + query)
                self.assertEqual(response.status_code, 302)
                self.assertEqual(response["Location"], target)
                self.assertIn("no-store", response["Cache-Control"])

    def test_member_invitation_survives_sign_in_and_records_the_sponsor(self):
        sponsor_user = _person("sponsor")
        sponsor = Membership.objects.create(user=sponsor_user, slack_user_id="USPONSOR1")
        self.client.force_login(sponsor_user)
        page = self.client.post("/community/slack/invite/", {"acknowledge": "on"})
        token = signing.dumps(sponsor.pk, salt="slack-member-invite")
        self.assertContains(page, "/slack?join=1&amp;invite=")
        applicant = _person("invitee")
        self.client.force_login(applicant)
        form = self.client.get(f"{JOIN}&invite={token}")
        self.assertContains(form, f'name="invite" value="{token}"')
        self.client.post(
            f"{JOIN}&invite={token}",
            {
                "about_me": "Invited bio",
                "invite": token,
                "public_profile_consent": "on",
                "rules_guidelines": "on",
                "rules_asking": "on",
                "rules_promotion": "on",
            },
        )
        self.assertEqual(Application.objects.get(user=applicant).sponsor_id, sponsor.pk)

    def test_both_partner_spellings_carry_the_code_into_the_request(self):
        PartnerCode.objects.create(
            partner_name="Synthetic Partner",
            code="SYNTH-JOIN",
            destination="/community/slack/",
            expires_at=timezone.now() + timedelta(days=30),
        )
        link = self.client.get("/p/SYNTH-JOIN/")
        self.assertEqual(link["Location"], "/slack?join=1&partner=SYNTH-JOIN#join")
        for key in ("partner", "code"):
            with self.subTest(key=key):
                user = _person(f"partner-{key}")
                self.client.force_login(user)
                form = self.client.get(f"{JOIN}&{key}=SYNTH-JOIN")
                self.assertContains(form, 'name="partner" value="SYNTH-JOIN"')
                self.client.post(
                    JOIN,
                    {
                        "about_me": "Partner bio",
                        "partner": "SYNTH-JOIN",
                        "public_profile_consent": "on",
                        "rules_guidelines": "on",
                        "rules_asking": "on",
                        "rules_promotion": "on",
                    },
                )
                intent = PendingIntent.objects.get(user=user, action="slack")
                self.assertEqual(intent.context.get("partner_code"), "SYNTH-JOIN")


class JoinStateBypassesSharedPageCacheTests(TestCase):
    """The shared anonymous page cache must never serve the plain landing for ?join=1."""

    VIEW = "content.review_views.slack"

    def test_join_query_addresses_no_stored_page(self):
        from core.page_cache import addressed_query

        self.assertIsNone(addressed_query(self.VIEW, "join=1"))
        self.assertIsNone(addressed_query(self.VIEW, "join=1&partner=SYNTH&utm_source=x"))

    def test_tracking_only_query_still_serves_the_canonical_landing(self):
        from core.page_cache import addressed_query

        self.assertEqual(addressed_query(self.VIEW, "utm_source=x"), "")
        self.assertEqual(addressed_query(self.VIEW, ""), "")
