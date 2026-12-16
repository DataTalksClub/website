"""Join Slack: the shared /slack landing and where its Join action goes (#670).

Synthetic accounts only. The landing stays one shared page with one action,
Join Slack, which opens the method chooser (/community/slack/join/); the
retired /slack?join=1 inline form and the /community/slack/ entry redirect
there with the link's own context, writing nothing; the retired
/onboarding/slack/ URL is a plain 404; every internal producer opens the
chooser directly or through those redirects; the join pages never show a
member's profile data.
"""

from datetime import timedelta
from urllib.parse import parse_qs, urlsplit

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
CHOOSER = "/community/slack/join/"
VOUCH = "/community/slack/join/vouch/"
JOIN = "/slack?join=1"
BIO = "A private synthetic bio 7f3a"
RULES = {"rules_guidelines": "on", "rules_asking": "on", "rules_promotion": "on"}
CONSENT = {"public_profile_consent": "on"}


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

    def test_slack_begin_goes_to_the_method_chooser(self):
        from django.test import RequestFactory

        request = RequestFactory().get("/")
        request.session = {}  # type: ignore[assignment]
        response = entry.begin(request, "slack", context={})
        self.assertEqual(response["Location"], CHOOSER)
        self.assertIn("no-store", response["Cache-Control"])

    def test_every_other_join_link_opens_the_chooser(self):
        """Email buttons and onboarding pages send a Join click to the chooser."""
        from course_management.public_urls import slack_join_url as email_join_url
        from courses.views.cohort_setup import slack_join_url as checklist_join_url
        from onboarding import services as onboarding_services

        # The email button and the course checklist open the chooser directly.
        self.assertTrue(email_join_url().endswith("/community/slack/join/"))
        self.assertEqual(checklist_join_url(), CHOOSER)
        # Onboarding's own copy points at the chooser directly.
        self.assertEqual(
            onboarding_services.slack_join_url(),
            f"{onboarding_services.site_url()}/community/slack/join/",
        )
        # The Slack request's own follow-up still opens the request page.
        self.assertTrue(onboarding_services.slack_request_url().endswith("/community/slack/"))
        # The confirmation page's unusable-link state (a 404 page that still
        # explains itself) offers the old entry, which redirects to the
        # chooser -- never the request page itself.
        response = self.client.get("/onboarding/confirm/not-a-real-token/")
        self.assertEqual(response.status_code, 404)
        self.assertContains(
            response, 'href="/community/slack/join/">Join DataTalks.Club Slack', status_code=404
        )
        self.assertNotContains(response, 'href="/community/slack/"', status_code=404)


class SlackLandingJoinTests(TestCase):
    def setUp(self):
        self.landing = self.client.get("/slack")
        if self.landing.status_code == 404:
            self.skipTest("The Slack landing record is not seeded in this database.")

    def test_signed_out_landing_is_shared_with_two_ways_to_join(self):
        response = self.landing
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("no-store", response.get("Cache-Control", ""))
        self.assertNotContains(response, "csrfmiddlewaretoken")
        self.assertNotContains(response, 'data-slack-join="')
        # One primary action in the banner: the method chooser. The shared,
        # cacheable landing never points at the retired join state.
        self.assertContains(response, f'href="{CHOOSER}">Join Slack</a>')
        self.assertNotContains(response, "next=%2Fslack%3Fjoin%3D1")
        # The two ways to join stay on the landing for everyone.
        self.assertContains(response, 'id="member-vouch"')
        self.assertContains(response, 'id="linkedin-verification"')

    def test_the_retired_join_state_redirects_to_the_chooser(self):
        response = self.client.get(JOIN + "&invite=synthetic-token&partner=SYNTH-JOIN")
        self.assertEqual(response.status_code, 302)
        self.assertEqual(urlsplit(response["Location"]).path, CHOOSER)
        self.assertEqual(
            parse_qs(urlsplit(response["Location"]).query),
            {"invite": ["synthetic-token"], "partner": ["SYNTH-JOIN"]},
        )
        self.assertIn("no-store", response["Cache-Control"])
        self.assertIn("private", response["Cache-Control"])
        # A stray POST of the retired form writes nothing and lands there too.
        stray = self.client.post(JOIN, {"about_me": "x"})
        self.assertEqual(stray.status_code, 302)
        self.assertEqual(stray["Location"], CHOOSER)
        self.assertFalse(PendingIntent.objects.exists())
        # The chooser itself is public and asks nothing.
        chooser = self.client.get(CHOOSER)
        self.assertNotContains(chooser, "<form")
        self.assertNotContains(chooser, "csrfmiddlewaretoken")
        # The method page sends a signed-out visitor to sign in and back,
        # keeping the link's own context (the next value rides encoded and
        # parses back whole).
        method = self.client.get(f"{VOUCH}?invite=synthetic-token&partner=SYNTH-JOIN")
        self.assertEqual(method.status_code, 302)
        self.assertEqual(urlsplit(method["Location"]).path, "/accounts/login/")
        self.assertEqual(
            parse_qs(urlsplit(method["Location"]).query)["next"],
            [f"{VOUCH}?invite=synthetic-token&partner=SYNTH-JOIN"],
        )

    def test_signed_in_landing_offers_the_join_chooser(self):
        self.client.force_login(_person("plain"))
        response = self.client.get("/slack")
        self.assertContains(response, f'href="{CHOOSER}">Join Slack</a>')
        self.assertNotContains(response, "Create a free account")

    def test_the_join_pages_never_ask_for_or_show_the_profile(self):
        user = _person("prefill", about_me=BIO, x_url="https://x.com/join_prefill")
        self.client.force_login(user)
        # The retired join state sends the member to the chooser, privately.
        response = self.client.get(JOIN)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], CHOOSER)
        self.assertIn("no-store", response["Cache-Control"])
        # The shared landing carries no member data.
        self.assertNotContains(self.client.get("/slack"), BIO)
        # The join pages never ask for or render the profile: it is edited in
        # the community profile editor where every member edits it.
        page = self.client.get(VOUCH)
        self.assertNotContains(page, BIO)
        self.assertNotContains(page, 'value="https://x.com/join_prefill"')
        self.assertNotContains(page, "<textarea")
        self.assertNotContains(page, 'name="about_me"')
        self.client.logout()
        self.assertNotContains(self.client.get("/slack"), BIO)
        self.assertNotContains(self.client.get(CHOOSER), BIO)

    def test_existing_request_shows_its_status_not_a_new_form(self):
        user = _person("applicant")
        services.apply(user)
        self.client.force_login(user)
        response = self.client.get(JOIN, follow=True)
        self.assertEqual(response.request["PATH_INFO"], "/community/slack/")
        self.assertContains(response, "Status: Awaiting approval")
        # The status is followed by the same chooser, never a second form.
        self.assertContains(response, f'href="{VOUCH}"')
        self.assertNotContains(response, "Get my vouch link")
        self.assertNotContains(response, 'name="public_profile_consent"')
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
        redirect = self.client.get(JOIN)
        self.assertEqual(redirect.status_code, 302)
        self.assertIn("no-store", redirect["Cache-Control"])
        response = self.client.get(redirect["Location"], follow=True)
        self.assertEqual(response.request["PATH_INFO"], "/community/slack/")
        self.assertContains(response, "You're already in Slack")
        self.assertContains(response, f'href="{WORKSPACE_URL}"')
        self.assertNotContains(response, "Short bio")
        self.assertFalse(Application.objects.filter(user=user).exists())

    def test_request_page_entry_sends_a_person_without_a_request_to_the_chooser(self):
        for query, carried in (
            ("?invite=synthetic-token", {"invite": ["synthetic-token"]}),
            ("?partner=SYNTH-JOIN", {"partner": ["SYNTH-JOIN"]}),
            ("?code=SYNTH-JOIN", {"code": ["SYNTH-JOIN"]}),
            ("", {}),
        ):
            with self.subTest(query=query):
                response = self.client.get("/community/slack/" + query)
                self.assertEqual(response.status_code, 302)
                self.assertEqual(urlsplit(response["Location"]).path, CHOOSER)
                self.assertEqual(parse_qs(urlsplit(response["Location"]).query), carried)
                self.assertIn("no-store", response["Cache-Control"])

    def test_member_invitation_survives_sign_in_and_records_the_sponsor(self):
        sponsor_user = _person("sponsor")
        sponsor = Membership.objects.create(user=sponsor_user, slack_user_id="USPONSOR1")
        self.client.force_login(sponsor_user)
        page = self.client.post("/community/slack/invite/", {"acknowledge": "on"})
        token = signing.dumps(sponsor.pk, salt="slack-member-invite")
        # The invitation opens the vouch method's page; the signed token rides
        # the query percent-encoded, and parsing the link's query returns it
        # whole.
        self.assertContains(page, f"{VOUCH}?invite=")
        invite_url = page.context["invite_url"]
        self.assertEqual(urlsplit(invite_url).path, VOUCH)
        self.assertEqual(parse_qs(urlsplit(invite_url).query), {"invite": [token]})
        applicant = _person("invitee", about_me="An invited member bio 9c1d")
        self.client.force_login(applicant)
        form = self.client.get(f"{VOUCH}?invite={token}")
        self.assertContains(form, f'name="invite" value="{token}"')
        self.client.post(f"{VOUCH}?invite={token}", {**RULES, **CONSENT, "invite": token})
        self.assertEqual(Application.objects.get(user=applicant).sponsor_id, sponsor.pk)

    def test_both_partner_spellings_carry_the_code_into_the_request(self):
        PartnerCode.objects.create(
            partner_name="Synthetic Partner",
            code="SYNTH-JOIN",
            destination="/community/slack/",
            expires_at=timezone.now() + timedelta(days=30),
        )
        # The partner link still lands on the old entry, which redirects to
        # the chooser with the code.
        link = self.client.get("/p/SYNTH-JOIN/")
        self.assertEqual(urlsplit(link["Location"]).path, "/slack")
        self.assertEqual(urlsplit(link["Location"]).fragment, "join")
        self.assertEqual(
            parse_qs(urlsplit(link["Location"]).query),
            {"join": ["1"], "partner": ["SYNTH-JOIN"]},
        )
        for key in ("partner", "code"):
            with self.subTest(key=key):
                user = _person(f"partner-{key}", about_me="A partner member bio 4e2f")
                self.client.force_login(user)
                form = self.client.get(f"{VOUCH}?{key}=SYNTH-JOIN")
                self.assertContains(form, 'name="partner" value="SYNTH-JOIN"')
                self.client.post(
                    f"{VOUCH}?{key}=SYNTH-JOIN",
                    {**RULES, **CONSENT, "partner": "SYNTH-JOIN"},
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
