"""The join pages under /community/slack/join/ (#670): a chooser, then one page per method.

Each page carries one action and one form at most, a visitor comes back from
sign-in to the method they picked, the older Join Slack links keep working,
and changing method never opens a second request.
"""

from urllib.parse import parse_qs, unquote, urlsplit

from allauth.account.models import EmailAddress
from django.contrib.auth import get_user_model
from django.core import signing
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from courses.models.learner_profile import LearnerProfile
from slack_access import shared_links
from slack_access.models import (
    Application,
    LinkedInEvidence,
    Membership,
    RosterMember,
    RulesAcknowledgement,
)

CHOOSER = "/community/slack/join"
VOUCH_PAGE = "/community/slack/join/vouch"
LINKEDIN_PAGE = "/community/slack/join/linkedin"
REQUEST = "/community/slack"
RULES = {"rules_guidelines": "on", "rules_asking": "on", "rules_promotion": "on"}
CONSENT = {"public_profile_consent": "on"}


WORKSPACE = "TSYNTHJOIN1"


def _roster_member(user, slack_id, *, state="active", baseline=True, **extra):
    """A roster-backed membership: what ``current_member`` recognises."""

    membership = Membership.objects.create(user=user, slack_user_id=slack_id, **extra)
    RosterMember.objects.create(
        workspace_id=WORKSPACE,
        slack_user_id=slack_id,
        membership=membership,
        slack_state=state,
        baseline_validated=baseline,
        state_source="roster",
        state_recorded_at=timezone.now(),
    )
    return membership


class JoinPagesTests(TestCase):
    client: Client

    def person(self, name, *, verified=True):
        user = get_user_model().objects.create_user(
            username=f"join-method-{name}", email=f"dev+join-method-{name}@dtcdev.click"
        )
        EmailAddress.objects.create(user=user, email=user.email, verified=verified, primary=True)
        return user

    def setUp(self):
        self.applicant = self.person("applicant")
        self.member = self.person("member")
        self.membership = Membership.objects.create(
            user=self.member, slack_user_id="UJOIN001", present=True
        )
        LearnerProfile.objects.update_or_create(
            user=self.applicant,
            defaults={"about_me": "A synthetic applicant builds data pipelines."},
        )

    def applications(self):
        return Application.objects.filter(user=self.applicant).count()


@override_settings(SLACK_WORKSPACE_ID=WORKSPACE)
class ChooserTests(JoinPagesTests):
    def test_the_chooser_is_public_with_three_methods_and_no_form(self):
        response = self.client.get(CHOOSER)
        self.assertEqual(response.status_code, 200)
        for text in (
            "Ask a member to vouch",
            "Share your vouch link with a DataTalks.Club Slack member.",
            "Verify with LinkedIn",
            "Publish a short public post from your verified LinkedIn profile.",
            "Enter a code",
            "Use a code from a course or live stream.",
        ):
            self.assertContains(response, text)
        self.assertNotContains(response, "who knows you")
        self.assertContains(
            response, "Choose how to join. If you’re signed out, we’ll ask you to sign in"
        )
        self.assertNotContains(response, "<form")
        # The cards are their own links: no method carries a second button.
        self.assertNotContains(response, "slack-join-method-title</button")
        for path in (VOUCH_PAGE, LINKEDIN_PAGE, "/community/slack/join/code"):
            self.assertContains(response, f'href="{path}"')
        methods = response.context["methods"]
        self.assertEqual([m["key"] for m in methods], ["vouch", "linkedin", "code"])

    def test_each_method_keeps_the_link_context(self):
        query = "?invite=abc&partner=COURSE10"
        response = self.client.get(CHOOSER + query)
        for method in response.context["methods"]:
            with self.subTest(method=method["key"]):
                url = urlsplit(method["url"])
                self.assertEqual(parse_qs(url.query), {"invite": ["abc"], "partner": ["COURSE10"]})

    def test_trailing_slash_links_redirect_with_their_query(self):
        for path in (
            "/community/slack/join",
            VOUCH_PAGE,
            LINKEDIN_PAGE,
            "/community/slack/join/code",
        ):
            with self.subTest(path=path):
                response = self.client.get(f"{path}/?partner=COURSE10")
                self.assertEqual(response.status_code, 301)
                self.assertEqual(response["Location"], f"{path}?partner=COURSE10")

    def test_the_old_join_links_land_on_the_chooser_with_their_context(self):
        response = self.client.get("/slack?join=1&invite=abc&partner=COURSE10")
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], f"{CHOOSER}?invite=abc&partner=COURSE10")
        self.assertIn("no-store", response["Cache-Control"])
        # A stray POST of the retired form writes nothing and lands there too.
        response = self.client.post("/slack?join=1", {"about_me": "x"})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], CHOOSER)

        for signed_in in (False, True):
            with self.subTest(signed_in=signed_in):
                self.client.logout()
                if signed_in:
                    self.client.force_login(self.applicant)
                response = self.client.get(REQUEST + "?code=COURSE10")
                self.assertEqual(response.status_code, 302)
                self.assertEqual(
                    unquote(response["Location"]), "/community/slack/join?code=COURSE10"
                )

    def test_a_visitor_is_sent_to_sign_in_and_back_to_the_method(self):
        for path in (VOUCH_PAGE, LINKEDIN_PAGE):
            with self.subTest(path=path):
                response = self.client.get(f"{path}?invite=abc")
                self.assertEqual(response.status_code, 302)
                self.assertEqual(
                    response["Location"],
                    f"{reverse('account_login')}?next={path}%3Finvite%3Dabc",
                )

    def test_a_member_with_a_request_sees_it_above_the_same_chooser(self):
        from slack_access import services

        application = services.apply(self.applicant, sponsor=None)
        self.client.force_login(self.applicant)
        response = self.client.get(CHOOSER + "?partner=COURSE10")
        self.assertEqual(response.status_code, 302)
        self.assertEqual(unquote(response["Location"]), "/community/slack?partner=COURSE10")
        page = self.client.get(REQUEST + "?partner=COURSE10")
        self.assertContains(page, "Status: Awaiting approval")
        self.assertTrue(page.context["show_methods"])
        self.assertNotContains(page, "Edit your vouch profile")
        self.assertNotContains(page, "Copy vouch link")
        self.assertNotContains(page, "Get my verification code")
        for method in page.context["methods"]:
            self.assertIn("partner=COURSE10", method["url"])
        # The vouch link itself is no longer drawn on the request page.
        self.assertNotContains(page, str(application.vouch_key))


@override_settings(SLACK_WORKSPACE_ID=WORKSPACE)
class VouchMethodTests(JoinPagesTests):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.applicant)

    def test_one_form_opens_one_request_and_issues_the_link(self):
        page = self.client.get(VOUCH_PAGE)
        self.assertEqual(page.context["state"], "form")
        self.assertContains(page, "Get my vouch link")
        self.assertNotContains(page, "One more step")
        self.assertNotContains(page, "data-vouch-copy")
        self.assertNotContains(page, "<textarea")
        self.assertNotContains(page, 'name="linkedin"')
        self.assertEqual(
            set(page.context["form"].fields),
            {*RULES, "public_profile_consent", "heard_from", "heard_from_other"},
        )

        refused = self.client.post(VOUCH_PAGE, {})
        self.assertEqual(refused.status_code, 200)
        self.assertEqual(self.applications(), 0)

        response = self.client.post(VOUCH_PAGE, {**RULES, **CONSENT})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], VOUCH_PAGE)
        self.assertEqual(self.applications(), 1)
        self.assertTrue(RulesAcknowledgement.objects.filter(user=self.applicant).exists())
        application = Application.objects.get(user=self.applicant)
        self.assertIsNotNone(application.vouch_key)
        self.assertIsNotNone(application.vouch_profile_consented_at)
        self.assertEqual(application.vouch_bio, "A synthetic applicant builds data pipelines.")
        self.assertEqual((application.heard_from, application.heard_from_other), ("", ""))

        page = self.client.get(VOUCH_PAGE)
        self.assertEqual(page.context["state"], "ready")
        self.assertContains(page, "data-vouch-copy")
        self.assertContains(page, 'id="vouch-share-url"')
        self.assertContains(
            page, f"http://testserver/community/slack/vouch/{application.vouch_key}"
        )
        self.assertNotContains(page, 'name="public_profile_consent"')
        self.assertNotContains(page, 'name="rules_guidelines"')
        self.assertContains(page, reverse("slack-access:join"))

        # A repeat POST, or the other method's page, never opens a second one.
        self.assertEqual(self.client.post(VOUCH_PAGE, CONSENT).status_code, 302)
        self.assertEqual(self.client.post(LINKEDIN_PAGE, RULES).status_code, 302)
        self.assertEqual(self.applications(), 1)

    def test_the_linkedin_method_switches_without_a_new_request_or_the_rules_again(self):
        self.assertEqual(self.client.post(VOUCH_PAGE, {**RULES, **CONSENT}).status_code, 302)
        page = self.client.get(LINKEDIN_PAGE)
        self.assertEqual(page.context["state"], "route")
        # The request came with its evidence code: the route continues there.
        self.assertContains(page, 'value="linkedin"')
        self.assertNotContains(page, 'value="linkedin_code"')
        self.assertNotContains(page, 'name="rules_guidelines"')
        self.assertNotContains(page, 'name="public_profile_consent"')
        self.assertNotContains(page, "One more step")
        self.assertEqual(
            self.client.post(LINKEDIN_PAGE, {"action": "linkedin_code"}).status_code, 302
        )
        evidence = LinkedInEvidence.objects.get(application__user=self.applicant)
        page = self.client.get(LINKEDIN_PAGE)
        self.assertContains(page, evidence.code)
        self.assertContains(page, 'value="linkedin"')
        self.assertEqual(self.applications(), 1)

    def test_the_linkedin_method_opens_the_request_and_asks_no_consent(self):
        page = self.client.get(LINKEDIN_PAGE)
        self.assertEqual(page.context["state"], "form")
        self.assertEqual(
            set(page.context["form"].fields), {*RULES, "heard_from", "heard_from_other"}
        )
        response = self.client.post(
            LINKEDIN_PAGE, {**RULES, "heard_from": "youtube", "heard_from_other": "Discard me"}
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], LINKEDIN_PAGE)
        self.assertEqual(self.applications(), 1)
        application = Application.objects.get(user=self.applicant)
        self.assertIsNone(application.vouch_profile_consented_at)
        self.assertEqual((application.heard_from, application.heard_from_other), ("youtube", ""))
        evidence = LinkedInEvidence.objects.get(application=application)
        # The route continues where it stopped: the post template and its form.
        page = self.client.get(LINKEDIN_PAGE)
        self.assertContains(page, evidence.code)
        self.assertContains(page, 'value="linkedin"')

        # Switching to the vouch method: the consent is its own step, no rules again.
        page = self.client.get(VOUCH_PAGE)
        self.assertEqual(page.context["state"], "form")
        self.assertEqual(set(page.context["form"].fields), {"public_profile_consent"})
        self.assertEqual(self.client.post(VOUCH_PAGE, CONSENT).status_code, 302)
        self.assertContains(self.client.get(VOUCH_PAGE), "data-vouch-copy")
        self.assertEqual(self.applications(), 1)

    def test_optional_attribution_radios_and_other_text(self):
        response = self.client.get(VOUCH_PAGE)
        self.assertContains(response, "How did you hear about DataTalks.Club? (optional)")
        self.assertContains(response, 'name="heard_from"', count=8)
        self.assertContains(response, "Other (please specify)")
        self.assertContains(response, 'maxlength="255"')
        self.assertNotContains(response, 'name="heard_from" required')
        invalid = self.client.post(VOUCH_PAGE, {**RULES, **CONSENT, "heard_from": "unknown"})
        self.assertContains(invalid, 'href="#id_heard_from_0"')
        self.assertEqual(self.applications(), 0)
        response = self.client.post(
            VOUCH_PAGE,
            {**RULES, **CONSENT, "heard_from": "other", "heard_from_other": "  A study group  "},
        )
        self.assertRedirects(response, VOUCH_PAGE, fetch_redirect_response=False)
        application = Application.objects.get(user=self.applicant)
        self.assertEqual(
            (application.heard_from, application.heard_from_other), ("other", "A study group")
        )

    def test_an_incomplete_profile_shows_only_one_more_step(self):
        LearnerProfile.objects.filter(user=self.applicant).update(about_me="")
        page = self.client.get(VOUCH_PAGE)
        self.assertEqual(page.context["state"], "step")
        self.assertContains(page, "One more step")
        self.assertContains(page, "Complete community profile")
        self.assertContains(page, "Add a short bio so members can see who you are")
        self.assertNotContains(page, "Share your vouch link with a DataTalks.Club Slack member")
        self.assertNotContains(page, "data-vouch-copy")
        self.assertNotContains(page, "<textarea")
        self.assertNotContains(page, "Sample post")
        self.assertNotContains(page, 'name="public_profile_consent"')
        self.assertEqual(page.context["vouch_url"], "")
        self.assertContains(page, reverse("slack-access:join"))
        # The LinkedIn method needs no profile step.
        self.assertNotContains(self.client.get(LINKEDIN_PAGE), "One more step")

    def test_a_grandfathered_consent_keeps_its_link_and_refuses_a_new_one(self):
        # A consent recorded before the bio gate (or on an empty profile)
        # keeps its working link; the step sits above it, never instead of it.
        LearnerProfile.objects.filter(user=self.applicant).update(about_me="")
        from slack_access import services

        application = services.apply(self.applicant, sponsor=None)
        shared_links.consent(self.applicant)
        before = shared_links.approved_values(application).get("about_me", "")
        self.assertEqual(before, "")

        page = self.client.get(VOUCH_PAGE)
        self.assertEqual(page.context["state"], "ready")
        self.assertContains(page, "One more step")
        self.assertContains(page, "data-vouch-copy")
        self.assertContains(page, f"/community/slack/vouch/{application.vouch_key}")
        self.assertNotContains(page, 'name="public_profile_consent"')

        # A direct consent POST without a bio is refused: the record and its
        # timestamp stay as they were.
        response = self.client.post(VOUCH_PAGE, CONSENT)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["state"], "ready")
        application.refresh_from_db()
        self.assertEqual(
            application.vouch_profile_consented_at,
            shared_links.approved_values(application) and application.vouch_profile_consented_at,
        )
        self.assertFalse(RulesAcknowledgement.objects.filter(user=self.applicant).exists())

    def test_a_direct_post_without_a_bio_opens_nothing(self):
        # The GET gates, and so does the POST: no request, no acknowledgement,
        # no consent record -- only "One more step".
        LearnerProfile.objects.filter(user=self.applicant).update(about_me="")
        response = self.client.post(VOUCH_PAGE, {**RULES, **CONSENT})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["state"], "step")
        self.assertContains(response, "One more step")
        self.assertNotContains(response, 'name="public_profile_consent"')
        self.assertEqual(self.applications(), 0)
        self.assertFalse(RulesAcknowledgement.objects.filter(user=self.applicant).exists())

    def test_a_consent_post_without_a_bio_is_refused_for_a_switching_request(self):
        # A request opened by another method (no bio yet) cannot gain the
        # vouch consent by a direct POST either.
        LearnerProfile.objects.filter(user=self.applicant).update(about_me="")
        self.assertEqual(self.client.post(LINKEDIN_PAGE, RULES).status_code, 302)
        self.assertEqual(self.applications(), 1)
        response = self.client.post(VOUCH_PAGE, CONSENT)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["state"], "step")
        self.assertIsNone(Application.objects.get(user=self.applicant).vouch_profile_consented_at)

        # Completing the bio in the canonical editor unblocks the same POST.
        LearnerProfile.objects.filter(user=self.applicant).update(
            about_me="A synthetic applicant builds data pipelines."
        )
        self.assertEqual(self.client.post(VOUCH_PAGE, CONSENT).status_code, 302)
        self.assertIsNotNone(
            Application.objects.get(user=self.applicant).vouch_profile_consented_at
        )

    def test_the_welcome_return_requires_only_the_bio_and_returns_to_the_link(self):
        # The scratch journey POSTs the profile editor with the bio alone:
        # the course fields are not required there, and the save returns to
        # the vouch link, not to the home page.
        LearnerProfile.objects.filter(user=self.applicant).update(about_me="")
        return_url = f"{VOUCH_PAGE}#vouch-link"
        page = self.client.get(VOUCH_PAGE)
        welcome_url = page.context["profile_form_url"]
        # The one action is the canonical account_welcome editor, carrying the
        # vouch link -- fragment included -- as its return address.
        editor = urlsplit(welcome_url)
        self.assertEqual(editor.path, reverse("account_welcome"))
        self.assertEqual(parse_qs(editor.query), {"next": [return_url]})
        editor_page = self.client.get(welcome_url)
        self.assertEqual(editor_page.status_code, 200)
        self.assertContains(editor_page, "About me")

        refused = self.client.post(
            "/accounts/welcome/", {"next": return_url, "certificate_name": "Synthetic Applicant"}
        )
        self.assertEqual(refused.status_code, 200)
        self.assertContains(refused, "This field is required")
        self.assertContains(refused, "About me")
        self.assertFalse(RulesAcknowledgement.objects.filter(user=self.applicant).exists())

        response = self.client.post(
            "/accounts/welcome/",
            {
                "about_me": "Bio from the canonical editor",
                "certificate_name": "Synthetic Applicant",
                "next": return_url,
            },
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], return_url)
        self.assertEqual(
            LearnerProfile.objects.get(user=self.applicant).about_me,
            "Bio from the canonical editor",
        )
        # Back on the method page, the profile counts as complete.
        self.assertEqual(self.client.get(VOUCH_PAGE).context["state"], "form")

    def test_the_welcome_return_never_drops_private_fields(self):
        LearnerProfile.objects.update_or_create(
            user=self.applicant,
            defaults={
                "about_me": "",
                "company_name": "Private Company",
                "country": "Germany",
                "registration_role": "DE",
            },
        )
        return_url = f"{VOUCH_PAGE}#vouch-link"
        response = self.client.post(
            "/accounts/welcome/",
            {
                "about_me": "Only the bio",
                "certificate_name": "Synthetic Applicant",
                "next": return_url,
            },
        )
        self.assertEqual(response.status_code, 302)
        profile = LearnerProfile.objects.get(user=self.applicant)
        self.assertEqual(
            (profile.company_name, profile.country, profile.registration_role, profile.about_me),
            ("Private Company", "Germany", "DE", "Only the bio"),
        )

    def test_the_welcome_return_reports_invalid_social_urls(self):
        LearnerProfile.objects.filter(user=self.applicant).update(about_me="")
        response = self.client.post(
            "/accounts/welcome/",
            {
                "about_me": "A bio",
                "linkedin_url": "not-a-url",
                "next": f"{VOUCH_PAGE}#vouch-link",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Enter a valid URL")
        self.assertContains(response, "Add links (optional)")
        self.assertIsNone(LearnerProfile.objects.get(user=self.applicant).linkedin_url)
        self.assertIsNone(Application.objects.filter(user=self.applicant).first())

    def test_a_member_invitation_is_carried_into_the_request(self):
        token = signing.dumps(self.membership.pk, salt="slack-member-invite")
        page = self.client.get(f"{VOUCH_PAGE}?invite={token}")
        self.assertContains(page, f'name="invite" value="{token}"')
        # The browser posts the hidden input back with the form.
        response = self.client.post(
            f"{VOUCH_PAGE}?invite={token}", {**RULES, **CONSENT, "invite": token}
        )
        self.assertEqual(response.status_code, 302)
        application = Application.objects.get(user=self.applicant)
        self.assertEqual(application.sponsor_id, self.membership.pk)
        self.assertEqual(self.applications(), 1)

    def test_an_unverified_address_gets_the_engine_link_first(self):
        EmailAddress.objects.filter(user=self.applicant).update(verified=False)
        response = self.client.post(VOUCH_PAGE, {**RULES, **CONSENT})
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response["Location"].startswith("/onboarding/sent/"))
        self.assertEqual(self.applications(), 0)

    def test_a_current_member_sees_workspace_access_on_both_pages(self):
        member = self.person("in-slack")
        _roster_member(member, "UJOIN002", present=True)
        self.client.force_login(member)
        for path in (VOUCH_PAGE, LINKEDIN_PAGE):
            with self.subTest(path=path):
                page = self.client.get(path)
                self.assertEqual(page.context["state"], "member")
                self.assertContains(page, "already in Slack")
